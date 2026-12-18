from pathlib import Path

import pytest

from base.clock.tests.fakes import system_clock
from base.host.remote_hosts import TargetResolutionError
from services.desktop.browser.routing.session import BrowserRoutes, RoutedBrowserSession


def _routes(home: Path, *, local_available: bool) -> BrowserRoutes:
    def identity(_method: str, _caller: str, _target: str) -> dict[str, object]:
        pytest.fail("a refused selector must not ask the caller authority")

    return BrowserRoutes(
        home=home,
        local_available=lambda: local_available,
        timers=system_clock(),
        connect_timeout_s=2,
        verify_caller=identity,
    )


async def test_local_listing_offers_the_host_argument(tmp_path: Path) -> None:
    async def local(request: dict[str, object]) -> object:
        assert request == {"method": "list_tools"}
        return [{"name": "take_snapshot", "inputSchema": {"type": "object"}}]

    session = RoutedBrowserSession(_routes(tmp_path, local_available=True), local_request=local)
    tools = await session.list_tools()
    host = tools.tools[0].input_schema["properties"]["host"]
    assert "ssh://<alias>" in host["description"]
    assert "meiva://" not in host["description"]


async def test_without_local_chrome_or_ssh_targets_the_tools_are_unavailable(
    tmp_path: Path,
) -> None:
    async def local(_: dict[str, object]) -> object:
        pytest.fail("headless Chrome must not dial a local socket")

    session = RoutedBrowserSession(_routes(tmp_path, local_available=False), local_request=local)
    with pytest.raises(RuntimeError, match="Chrome tools are unavailable"):
        _ = await session.list_tools()
    with pytest.raises(RuntimeError, match="Local Chrome is unavailable"):
        await session.call_tool("take_snapshot", {})


async def test_a_cluster_selector_is_refused_with_the_ssh_route(tmp_path: Path) -> None:
    async def impossible(_: dict[str, object]) -> object:
        pytest.fail("a cluster selector must not reach a local browser")

    session = RoutedBrowserSession(
        _routes(tmp_path, local_available=True), local_request=impossible
    )
    session.client_agent_id = 427
    session.browser_caller = "verified-fixture"
    with pytest.raises(TargetResolutionError, match="ssh://<alias>"):
        await session.call_tool("take_snapshot", {"host": "meiva://main-mini"})


@pytest.mark.parametrize(
    "host", ["10.0.0.2", "ssh://missing", "meiva://../host", "http://other", "local\n"]
)
async def test_invalid_host_fails_before_network_access(tmp_path: Path, host: str) -> None:
    async def impossible(_: dict[str, object]) -> object:
        pytest.fail("invalid host must not reach a local browser")

    session = RoutedBrowserSession(
        _routes(tmp_path, local_available=False), local_request=impossible
    )
    session.client_agent_id = 12
    with pytest.raises(ValueError):
        await session.call_tool("take_snapshot", {"host": host})
