"""One built web app and one browser for every test in this directory."""

from __future__ import annotations

from collections.abc import Generator
from pathlib import Path

import pytest
from playwright.sync_api import Browser, sync_playwright

from .server import BrowserE2EHarness, start_harness

_REPO_ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture(scope="session")
def e2e_harness() -> Generator[BrowserE2EHarness]:
    with start_harness(_REPO_ROOT) as harness:
        yield harness


@pytest.fixture(scope="session")
def chromium_browser() -> Generator[Browser]:
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            yield browser
        finally:
            browser.close()
