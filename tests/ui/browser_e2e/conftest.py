"""One build of the web app for the session, one server and one browser for each test file.

The browser is not for the session: Playwright's sync API keeps an event loop running for as long
as it is open, and every later test of the same worker that starts its own loop would fail.
"""

from __future__ import annotations

from collections.abc import Generator
from pathlib import Path

import pytest
from playwright.sync_api import Browser, sync_playwright

from base.host.boundary.untyped import object_of

from .pages import DESKTOP, MOBILE, Journey, recorded_page
from .server import BrowserE2EHarness, built_web, start_harness

_REPO_ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture(scope="session")
def web_build() -> Generator[Path]:
    with built_web(_REPO_ROOT) as web:
        yield web


@pytest.fixture(scope="module")
def e2e_harness(web_build: Path) -> Generator[BrowserE2EHarness]:
    with start_harness(_REPO_ROOT, prebuilt=web_build) as harness:
        yield harness


@pytest.fixture(scope="module")
def chromium_browser() -> Generator[Browser]:
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            yield browser
        finally:
            browser.close()


@pytest.fixture(params=["desktop", "phone"])
def journey(
    request: pytest.FixtureRequest, e2e_harness: BrowserE2EHarness, chromium_browser: Browser
) -> Generator[Journey]:
    phone = object_of(getattr, request, "param") == "phone"
    e2e_harness.state.reset()
    viewport = MOBILE if phone else DESKTOP
    with recorded_page(chromium_browser, viewport, touch=phone) as (page, recorder):
        yield Journey(page, e2e_harness.state, e2e_harness.origin, recorder, phone)
        # A held image would keep its request open past the page.
        e2e_harness.state.media_held = False
