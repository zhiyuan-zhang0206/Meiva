from __future__ import annotations

from typing import Literal

import pytest

from meiva.support.context.tests.agents import agent_uuid
from meiva_meta_harness.desktop.browser import page_lifecycle
from meiva_meta_harness.desktop.browser.tests.test_browser_mcp_daemon import (
    add_user_page,
    browser_daemon_with_fake_upstream,
    chrome,
    expire,
)


@pytest.mark.parametrize("cleanup", ["release", "expiry"])
async def test_selected_user_page_survives_automatic_cleanup(
    cleanup: Literal["release", "expiry"],
) -> None:
    daemon, upstream = browser_daemon_with_fake_upstream()
    add_user_page(daemon, upstream, 99, "http://localhost:9999/user-tab")
    await daemon.call_tool_for_agent("select_page", {"pageId": 99}, agent_uuid(7))
    assert daemon.pages.get_agent_page(agent_uuid(7)) == 99
    assert daemon.pages.records == {}
    upstream.calls.clear()
    if cleanup == "release":
        assert await page_lifecycle.release_agent_page(daemon, agent_uuid(7)) is None
        assert daemon.pages.get_agent_page(agent_uuid(7)) is None
    else:
        assert await page_lifecycle.reap_expired_pages(daemon) == 0

    assert upstream.pages == {99: "http://localhost:9999/user-tab"}
    assert chrome(daemon).closed == []


async def test_owned_page_keeps_creation_deadline_after_switching_to_user_tab() -> None:
    daemon, upstream = browser_daemon_with_fake_upstream()
    await daemon.call_tool_for_agent(
        "new_page", {"url": "https://example.com/owned"}, agent_uuid(7)
    )
    add_user_page(daemon, upstream, 99, "https://example.com/user-tab")
    deadline = daemon.pages.record_for_page(1)
    await daemon.call_tool_for_agent("select_page", {"pageId": 99}, agent_uuid(7))
    assert daemon.pages.record_for_page(1) == deadline

    expire(daemon, 1)
    assert await page_lifecycle.reap_expired_pages(daemon) == 1
    assert upstream.pages == {99: "https://example.com/user-tab"}


async def test_release_after_switching_to_user_tab_closes_owned_page_only() -> None:
    daemon, upstream = browser_daemon_with_fake_upstream()
    await daemon.call_tool_for_agent(
        "new_page", {"url": "https://example.com/owned"}, agent_uuid(7)
    )
    add_user_page(daemon, upstream, 99, "https://example.com/user-tab")
    await daemon.call_tool_for_agent("select_page", {"pageId": 99}, agent_uuid(7))
    assert await page_lifecycle.release_agent_page(daemon, agent_uuid(7)) == 1
    assert daemon.pages.get_agent_page(agent_uuid(7)) is None
    assert upstream.pages == {99: "https://example.com/user-tab"}
