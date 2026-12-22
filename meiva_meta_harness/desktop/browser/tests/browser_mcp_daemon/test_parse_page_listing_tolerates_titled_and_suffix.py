from __future__ import annotations

import asyncio

import pytest

from base.host.boundary.json_values import is_object_dict
from base.telemetry.tests.capture.event_capture import EmittedEvents
from base.telemetry.tests.capture.event_capture import emitted_events as emitted_events
from meiva.support.context.tests.agents import agent_uuid
from meiva_meta_harness.desktop.browser import page_lifecycle
from meiva_meta_harness.desktop.browser.mcp_daemon import text_of
from meiva_meta_harness.desktop.browser.page_lifecycle import (
    DEFAULT_PAGE_TTL_SECONDS,
    parse_page_listing,
)
from meiva_meta_harness.desktop.browser.tests.test_browser_mcp_daemon import (
    FakeUpstream,
    TitledListing,
    add_user_page,
    browser_daemon_with_fake_upstream,
    chrome,
    expire,
    new_daemon,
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


async def test_page_ttl_default_comes_from_config() -> None:
    d = new_daemon(FakeUpstream(), default_ttl_seconds=120.0)
    await d.call_tool_for_agent("new_page", {"url": "x"}, agent_uuid(7))
    assert 100 < ttl_remaining(d, 1) <= 120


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
    assert d.pages.get_agent_page(agent_uuid(7)) is None
    assert d.pages.get_agent_page(agent_uuid(8)) == 2
    assert d.pages.record_for_page(1) is None
    assert d.pages.record_for_page(2) is not None


async def test_reap_expired_pages_closes_titled_isolated_page() -> None:
    up = TitledListing()
    d = new_daemon(up)
    await d.call_tool_for_agent("new_page", {"url": "https://discord.com/app"}, agent_uuid(7))
    up.isolated[1] = "discord-reg-7"
    up.calls.clear()
    expire(d, 1)

    closed = await page_lifecycle.reap_expired_pages(d)

    assert closed == 1
    assert up.pages == {}
    assert len(chrome(d).closed) == 1
    assert d.pages.record_for_page(1) is None
    assert d.pages.get_agent_page(agent_uuid(7)) is None


async def test_reap_expired_pages_never_touches_unregistered_page() -> None:
    d, up = browser_daemon_with_fake_upstream()
    add_user_page(d, up, 99, "https://user.example.com/mine")
    assert await page_lifecycle.reap_expired_pages(d) == 0
    assert up.pages == {99: "https://user.example.com/mine"}
    assert chrome(d).closed == []


async def test_reap_expired_pages_drops_slot_when_page_already_gone() -> None:
    d, up = browser_daemon_with_fake_upstream()
    await d.call_tool_for_agent("new_page", {"url": "x"}, agent_uuid(7))
    del up.pages[1]
    chrome(d).upstream_page_closed(1)
    up.calls.clear()
    expire(d, 1)

    assert await page_lifecycle.reap_expired_pages(d) == 0
    assert chrome(d).closed == []
    assert d.pages.records == {}


async def test_reap_expired_pages_idempotent() -> None:
    d, up = browser_daemon_with_fake_upstream()
    await d.call_tool_for_agent("new_page", {"url": "x"}, agent_uuid(7))
    up.calls.clear()
    expire(d, 1)

    await page_lifecycle.reap_expired_pages(d)
    await page_lifecycle.reap_expired_pages(d)

    assert len(chrome(d).closed) == 1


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


async def test_renew_page_defaults_to_configured_ttl() -> None:
    d = new_daemon(FakeUpstream(), default_ttl_seconds=120.0)
    await d.call_tool_for_agent("new_page", {"url": "x"}, agent_uuid(7))

    res = await d.call_tool_for_agent("renew_page", {}, agent_uuid(7))

    assert not res.is_error
    assert 100 < ttl_remaining(d, 1) <= 120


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


async def test_renew_page_needs_current_page() -> None:
    d, _up = browser_daemon_with_fake_upstream()
    res = await d.call_tool_for_agent("renew_page", {"ttl": 60}, agent_uuid(7))
    assert res.is_error
    assert "no current page" in text_of(res)


async def test_renew_page_rejects_unmanaged_page() -> None:
    d, up = browser_daemon_with_fake_upstream()
    add_user_page(d, up, 99, "https://user.example.com/mine")
    d.pages.set_agent_page(agent_uuid(7), 99)

    res = await d.call_tool_for_agent("renew_page", {"ttl": 60}, agent_uuid(7))

    assert res.is_error
    assert "no page TTL" in text_of(res)
    assert d.pages.records == {}


async def test_ttl_expiry_surfaces_native_no_page_red_green() -> None:
    d, up = browser_daemon_with_fake_upstream()
    await d.call_tool_for_agent("new_page", {"url": "https://example.com/app"}, agent_uuid(7))
    ok = await d.call_tool_for_agent("take_snapshot", {}, agent_uuid(7))
    assert not ok.is_error
    expire(d, 1)
    assert await page_lifecycle.reap_expired_pages(d) == 1

    after = await d.call_tool_for_agent("take_snapshot", {}, agent_uuid(7))

    assert after.is_error
    assert "No page selected" in text_of(after)
    assert "expired" not in text_of(after).lower()

    nav = await d.call_tool_for_agent(
        "navigate_page", {"url": "https://example.com/app"}, agent_uuid(7)
    )
    assert not nav.is_error
    assert up.pages == {2: "https://example.com/app"}
    assert d.pages.get_agent_page(agent_uuid(7)) == 2
    assert d.pages.record_for_page(2) is not None
    assert d.pages.record_for_page(1) is None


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


async def test_close_page_drops_ttl_slot() -> None:
    d, _up = browser_daemon_with_fake_upstream()
    await d.call_tool_for_agent("new_page", {"url": "x"}, agent_uuid(7))
    res = await d.call_tool_for_agent("close_page", {"pageId": 1}, agent_uuid(7))
    assert not res.is_error
    assert d.pages.records == {}


async def test_release_agent_page_drops_ttl_slot() -> None:
    d, _up = browser_daemon_with_fake_upstream()
    await d.call_tool_for_agent("new_page", {"url": "x"}, agent_uuid(7))
    await page_lifecycle.release_agent_page(d, agent_uuid(7))
    assert d.pages.records == {}


async def test_renew_page_requires_agent_identity_on_legacy_path() -> None:
    d, up = browser_daemon_with_fake_upstream()
    res, page = await d.call_tool("renew_page", {"ttl": 60}, None)
    assert res.is_error
    assert "requires an agent identity" in text_of(res)
    assert page is None
    assert not up.calls


async def test_list_tools_appends_renew_page() -> None:
    d, _up = browser_daemon_with_fake_upstream()
    tools = await d.list_tools()
    names = [t["name"] for t in tools]
    assert "take_snapshot" in names
    renew = [t for t in tools if t["name"] == "renew_page"]
    assert len(renew) == 1
    schema = renew[0]["inputSchema"]
    assert is_object_dict(schema)
    properties = schema["properties"]
    assert is_object_dict(properties)
    ttl = properties["ttl"]
    assert is_object_dict(ttl)
    assert ttl["type"] == "number"


async def test_renew_page_emits_audit_event(emitted_events: EmittedEvents) -> None:
    d, _up = browser_daemon_with_fake_upstream()
    await d.call_tool_for_agent("new_page", {"url": "x"}, agent_uuid(7))
    emitted_events.clear()

    res = await d.call_tool_for_agent("renew_page", {"ttl": 60}, agent_uuid(7))

    assert not res.is_error
    emitted = list(emitted_events)
    assert (emitted[0].category, emitted[0].event_name) == ("telemetry", "chrome_page_ttl_renewed")
    assert emitted[0].agent_id == agent_uuid(7)
    assert emitted[0].attributes["ttl_s"] == 60
    assert isinstance(emitted[0].attributes["ttl_s"], int)

    res2 = await d.call_tool_for_agent("renew_page", {"ttl": 90.9}, agent_uuid(7))
    assert not res2.is_error
    emitted = list(emitted_events)
    assert emitted[1].attributes["ttl_s"] == 91
    assert isinstance(emitted[1].attributes["ttl_s"], int)


async def test_expiry_emits_audit_event(emitted_events: EmittedEvents) -> None:
    d, _up = browser_daemon_with_fake_upstream()
    await d.call_tool_for_agent("new_page", {"url": "https://example.com/old"}, agent_uuid(7))
    expire(d, 1)
    emitted_events.clear()

    assert await page_lifecycle.reap_expired_pages(d) == 1

    emitted = list(emitted_events)
    assert (emitted[0].category, emitted[0].event_name) == ("log", "chrome_page_ttl_expired")
    assert emitted[0].attributes["page_id"] == 1
    assert emitted[0].agent_id == agent_uuid(7)
