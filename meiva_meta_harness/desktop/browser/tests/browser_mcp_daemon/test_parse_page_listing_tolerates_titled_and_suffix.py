from __future__ import annotations

import asyncio

import pytest

from base.telemetry.tests.capture.event_capture import emitted_events as emitted_events
from meiva.support.context.tests.agents import agent_uuid
from meiva_meta_harness.desktop.browser import page_lifecycle
from meiva_meta_harness.desktop.browser.mcp_daemon import text_of
from meiva_meta_harness.desktop.browser.page_lifecycle import (
    DEFAULT_PAGE_TTL_SECONDS,
    parse_page_listing,
)
from meiva_meta_harness.desktop.browser.tests.test_browser_mcp_daemon import (
    add_user_page,
    browser_daemon_with_fake_upstream,
    chrome,
    expire,
    ttl_remaining,
)


def test_parse_page_listing_tolerates_titled_and_suffix_shapes() -> None:
    assert parse_page_listing(
        "  29: Discord (https://discord.com/app) [selected] isolatedContext=discord-reg-7"
    ) == {29: "https://discord.com/app"}
    assert parse_page_listing("  4: My Page (https://example.com/x)") == {
        4: "https://example.com/x"
    }
    assert parse_page_listing("  5: https://x isolatedContext=reg-7") == {5: "https://x"}
    assert parse_page_listing("  6: My Page (draft) (https://url)") == {6: "https://url"}
    assert parse_page_listing("  7: https://en.wikipedia.org/wiki/Foo_(bar)") == {
        7: "https://en.wikipedia.org/wiki/Foo_(bar)"
    }
    assert parse_page_listing("  8: Wiki Page (https://en.wikipedia.org/wiki/Foo_(bar))") == {
        8: "https://en.wikipedia.org/wiki/Foo_(bar)"
    }


async def test_new_page_registers_ttl_on_both_creation_paths() -> None:
    d, _up = browser_daemon_with_fake_upstream()
    default = DEFAULT_PAGE_TTL_SECONDS
    await d.call_tool_for_agent("new_page", {"url": "https://example.com/a"}, agent_uuid(7))
    assert 0 < ttl_remaining(d, 1) <= default
    await d.call_tool_for_agent("navigate_page", {"url": "https://example.com/b"}, agent_uuid(8))
    assert 0 < ttl_remaining(d, 2) <= default


async def test_reap_expired_pages_closes_only_expired_stack_pages() -> None:
    d, up = browser_daemon_with_fake_upstream()
    await d.call_tool_for_agent("new_page", {"url": "https://example.com/old"}, agent_uuid(7))
    await d.call_tool_for_agent("new_page", {"url": "https://example.com/fresh"}, agent_uuid(8))
    add_user_page(d, up, 99, "https://user.example.com/mine")
    up.calls.clear()
    expire(d, 1)

    closed = await page_lifecycle.reap_expired_pages(d)

    assert closed == 1
    assert up.pages == {
        2: "https://example.com/fresh",
        99: "https://user.example.com/mine",
    }
    assert len(chrome(d).closed) == 1
    assert d.pages.affinity.get(agent_uuid(7)) is None
    assert d.pages.affinity.get(agent_uuid(8)) == 2
    assert d.pages.record_for_page(1) is None
    assert d.pages.record_for_page(2) is not None


async def test_reap_expired_pages_never_touches_unregistered_page() -> None:
    d, up = browser_daemon_with_fake_upstream()
    add_user_page(d, up, 99, "https://user.example.com/mine")
    assert await page_lifecycle.reap_expired_pages(d) == 0
    assert up.pages == {99: "https://user.example.com/mine"}
    assert chrome(d).closed == []


async def test_renew_page_extends_deadline_and_sweep_keeps_it() -> None:
    d, up = browser_daemon_with_fake_upstream()
    await d.call_tool_for_agent("new_page", {"url": "x"}, agent_uuid(7))
    d.pages.set_deadline(d.pages.page_targets[1], d.pages.now() + 1.0)
    up.calls.clear()

    res = await d.call_tool_for_agent("renew_page", {"ttl": 3600}, agent_uuid(7))

    assert not res.is_error
    assert "renewed" in text_of(res)
    assert 3500 < ttl_remaining(d, 1) <= 3600
    assert await page_lifecycle.reap_expired_pages(d) == 0
    assert up.pages == {1: "x"}


async def test_renew_page_rejected_after_deadline() -> None:
    d, _up = browser_daemon_with_fake_upstream()
    await d.call_tool_for_agent("new_page", {"url": "x"}, agent_uuid(7))
    expire(d, 1)

    res = await d.call_tool_for_agent("renew_page", {"ttl": 60}, agent_uuid(7))

    assert res.is_error
    assert "cannot be renewed" in text_of(res)
    assert await page_lifecycle.reap_expired_pages(d) == 1


async def test_renew_page_rejects_bad_arguments() -> None:
    d, _up = browser_daemon_with_fake_upstream()
    await d.call_tool_for_agent("new_page", {"url": "x"}, agent_uuid(7))
    for bad in (0, -5, float("inf"), "60", True):
        res = await d.call_tool_for_agent("renew_page", {"ttl": bad}, agent_uuid(7))
        assert res.is_error, bad
    res = await d.call_tool_for_agent("renew_page", {"ttl": 90_000}, agent_uuid(7))
    assert res.is_error
    assert "at most 86400" in text_of(res)
    with pytest.raises(ValueError, match=r"unknown argument.*bogus"):
        await d.call_tool_for_agent("renew_page", {"bogus": 1}, agent_uuid(7))


async def test_renew_page_rejects_unmanaged_page() -> None:
    d, up = browser_daemon_with_fake_upstream()
    add_user_page(d, up, 99, "https://user.example.com/mine")
    d.pages.set_agent_page(agent_uuid(7), 99)

    res = await d.call_tool_for_agent("renew_page", {"ttl": 60}, agent_uuid(7))

    assert res.is_error
    assert "no page TTL" in text_of(res)
    assert d.pages.records == {}


async def test_expired_page_reaper_leaves_a_dead_localhost_page_until_its_deadline() -> None:
    d, up = browser_daemon_with_fake_upstream()
    await d.call_tool_for_agent("new_page", {"url": "http://localhost:9/dev"}, agent_uuid(7))
    up.calls.clear()
    stop = asyncio.Event()
    reaper = asyncio.create_task(
        page_lifecycle.expired_page_reaper(d, stop, sweep_interval_s=0.01, startup_delay_s=0.0)
    )
    try:
        await asyncio.sleep(0.2)
        assert up.pages == {1: "http://localhost:9/dev"}
        assert chrome(d).closed == []

        expire(d, 1)
        for _ in range(100):
            if not up.pages:
                break
            await asyncio.sleep(0.01)
        assert up.pages == {}
        assert d.pages.records == {}
    finally:
        stop.set()
        await reaper


async def test_renew_page_requires_agent_identity_on_legacy_path() -> None:
    d, up = browser_daemon_with_fake_upstream()
    res, page = await d.call_tool("renew_page", {"ttl": 60}, None)
    assert res.is_error
    assert "requires an agent identity" in text_of(res)
    assert page is None
    assert not up.calls
