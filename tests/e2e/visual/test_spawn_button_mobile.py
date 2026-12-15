from __future__ import annotations

import json
import os
from collections.abc import Iterator

import pytest
from playwright.sync_api import Browser, BrowserContext, Page, Playwright, Route

from tests.e2e._ports import FRONTEND_URL

_OVERRIDE_BASE_URL = os.environ.get("MEIVA_MOBILE_TEST_BASE_URL")


_STUB_STATUS_BODY: dict[str, object] = {
    "cluster": {
        "machines": [
            {
                "name": "runner-a",
                "role": "agent-runner",
                "online": True,
                "paused": False,
            },
            {
                "name": "test-host",
                "role": "agent-runner",
                "online": True,
                "paused": False,
            },
        ],
    },
    "scheduler": {"upcoming": []},
    "services": {"services": []},
    "shells": {"shells": []},
}

_API_STUBS: dict[str, object] = {
    "/api/status": _STUB_STATUS_BODY,
    "/api/agents": {"agents": [], "next_cursor": None},
    "/api/agents/roster": {"agents": [], "ancestors": []},
    "/api/stats/dashboard": {
        "working_count": 0,
        "window_hours": 24,
        "tokens": {"input": 0, "output": 0, "cache_read": 0, "cache_hit_pct": 0},
        "cost_usd": 0,
        "subscription_cost_usd": 0,
        "openai_cost_usd": 0,
        "anthropic_cost_usd": 0,
        "google_cost_usd": 0,
        "alerts": {"state": "ok", "firing": 0, "critical": 0, "error": 0, "warning": 0},
        "diagnostics": {
            "active_classes": 0,
            "archived_classes": 0,
            "active_events": 0,
            "archived_events": 0,
            "errors": 0,
            "warnings": 0,
            "deployed_sha": None,
        },
        "plugin_stats": [],
    },
    "/api/system": {"cpu_percent": 0, "mem_percent": 0, "disk_percent": 0},
}


@pytest.fixture(scope="session")
def webkit_browser(playwright_runtime: Playwright) -> Iterator[Browser]:
    """Playwright `webkit` browser — closest local match to iOS Chrome's
    runtime (iOS forces every browser to WebKit). Reuses the session-shared
    `playwright_runtime` because sync_playwright rejects nested entries.
    """
    browser = playwright_runtime.webkit.launch(headless=True)
    try:
        yield browser
    finally:
        browser.close()


_IPHONE_14_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 16_0 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/26.4 "
    "Mobile/15E148 Safari/604.1"
)


def _iphone_context(browser: Browser) -> BrowserContext:
    return browser.new_context(
        user_agent=_IPHONE_14_UA,
        viewport={"width": 390, "height": 664},
        device_scale_factor=3,
        is_mobile=True,
        has_touch=True,
    )


def _open_with_status_stub(ctx: BrowserContext, base_url: str) -> Page:
    page = ctx.new_page()

    if base_url == FRONTEND_URL:

        def _stub(route: Route) -> None:
            path = route.request.url.split("?")[0].rsplit("/api/", 1)
            endpoint = "/api/" + path[1] if len(path) == 2 else "/api/_unknown"
            body = _API_STUBS.get(endpoint)
            if body is not None:
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(body),
                )
            else:
                route.fulfill(status=204)

        page.route("**/api/**", _stub)

    page.goto(base_url, wait_until="domcontentloaded")
    hamburger = page.locator('[aria-label="Open sidebar"]')
    hamburger.wait_for(state="visible", timeout=10_000)
    hamburger.click()
    page.wait_for_selector(
        '[aria-label="Spawn Agent"][aria-haspopup="dialog"]:visible',
        timeout=20_000,
    )
    return page


@pytest.mark.skipif(
    not _OVERRIDE_BASE_URL,
    reason=(
        "Set MEIVA_MOBILE_TEST_BASE_URL to a reachable frontend (e.g. the "
        "deployed prod URL) to run. The default CI image does not ship the "
        "Playwright webkit binary, and the frontend_proc fallback is flaky "
        "under stubbed routes — track as follow-up."
    ),
)
def test_spawn_popover_opens_on_mobile_tap(
    request: pytest.FixtureRequest,
    webkit_browser: Browser,
) -> None:
    if _OVERRIDE_BASE_URL:
        base_url = _OVERRIDE_BASE_URL
    else:
        request.getfixturevalue("frontend_proc")
        base_url = FRONTEND_URL

    ctx = _iphone_context(webkit_browser)
    try:
        page = _open_with_status_stub(ctx, base_url)
        spawn_button = page.locator('[aria-label="Spawn Agent"][aria-haspopup="dialog"]:visible')
        assert spawn_button.count() == 1, (
            f"expected exactly one visible picker, got {spawn_button.count()}"
        )

        spawn_button.tap()

        popover_header = page.get_by_text("Spawn on", exact=True)
        popover_header.wait_for(state="visible", timeout=2000)
    finally:
        ctx.close()
