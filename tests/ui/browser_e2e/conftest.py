"""One built web app and one browser for each test file.

Not for the session: Playwright's sync API keeps an event loop running for as long as it is open,
and every later test of the same worker that starts its own loop would fail.
"""

from __future__ import annotations

from collections.abc import Generator
from pathlib import Path

import pytest
from playwright.sync_api import Browser, sync_playwright

from .server import BrowserE2EHarness, start_harness

_REPO_ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture(scope="module")
def e2e_harness() -> Generator[BrowserE2EHarness]:
    with start_harness(_REPO_ROOT) as harness:
        yield harness


@pytest.fixture(scope="module")
def chromium_browser() -> Generator[Browser]:
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            yield browser
        finally:
            browser.close()
