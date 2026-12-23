# meiva:link meiva_meta_harness/desktop/browser/docs/tab-groups.md
from __future__ import annotations

import random
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import pytest

from base.clock import SYSTEM_TIMERS
from base.host.env.tests import port_lease
from meiva_meta_harness.desktop.browser.tab_groups.auto_pin import (
    AUTO_PIN_PREF,
    SETTINGS_URL,
    stop_pinning_new_tab_groups,
)
from meiva_meta_harness.desktop.browser.tab_groups.tests.test_grouping import FakeChrome


class SettingsPage:
    def __init__(
        self, *, pinning: bool, not_ready: int = 0, stuck: bool = False, broken: bool = False
    ) -> None:
        self.pinning = pinning
        self.not_ready = not_ready
        self.stuck = stuck
        self.broken = broken
        self.created: list[dict[str, Any]] = []
        self.closed: list[str] = []
        self.writes = 0

    def handlers(self) -> dict[str, Any]:
        return {
            "Target.createTarget": self._create,
            "Target.attachToTarget": {"sessionId": "S9"},
            "Runtime.evaluate": self._evaluate,
            "Target.closeTarget": self._close,
        }

    def _create(self, params: dict[str, Any]) -> dict[str, Any]:
        self.created.append(params)
        return {"targetId": "SETTINGS"}

    def _close(self, params: dict[str, Any]) -> dict[str, Any]:
        self.closed.append(params["targetId"])
        return {"success": True}

    def _evaluate(self, params: dict[str, Any]) -> dict[str, Any]:
        expression: str = params["expression"]
        if expression.startswith("typeof "):
            if self.not_ready > 0:
                self.not_ready -= 1
                return {"result": {"type": "string", "value": "undefined"}}
            return {"result": {"type": "string", "value": "function"}}
        assert AUTO_PIN_PREF in expression
        if self.broken:
            return {
                "result": {"type": "object"},
                "exceptionDetails": {"text": "settingsPrivate is not available"},
            }
        if ".setPref(" in expression:
            self.writes += 1
            if not self.stuck:
                self.pinning = False
            return {"result": {"type": "boolean", "value": True}}
        return {"result": {"type": "boolean", "value": self.pinning}}


@pytest.fixture
async def chrome_factory() -> AsyncIterator[Callable[[SettingsPage], Awaitable[FakeChrome]]]:
    started: list[FakeChrome] = []

    async def start(page: SettingsPage) -> FakeChrome:
        chrome = await FakeChrome.start(page.handlers())
        started.append(chrome)
        return chrome

    yield start
    for chrome in started:
        await chrome.close()


def _messages(records: list[dict[str, Any]], level: str) -> list[str]:
    return [r["message"] for r in records if r["level"].name == level]


async def test_a_pinning_chrome_is_turned_off_from_a_background_tab_that_is_closed_again(
    loguru_records: list[dict[str, Any]],
    chrome_factory: Callable[[SettingsPage], Awaitable[FakeChrome]],
) -> None:
    page = SettingsPage(pinning=True)
    chrome = await chrome_factory(page)

    await stop_pinning_new_tab_groups(chrome.port, timers=SYSTEM_TIMERS)

    assert page.pinning is False and page.writes == 1
    assert page.created == [{"url": SETTINGS_URL, "background": True}]
    assert page.closed == ["SETTINGS"]
    assert _messages(loguru_records, "WARNING") == []
    assert any("turned off" in m for m in _messages(loguru_records, "INFO"))


async def test_an_already_off_setting_is_only_read(
    loguru_records: list[dict[str, Any]],
    chrome_factory: Callable[[SettingsPage], Awaitable[FakeChrome]],
) -> None:
    page = SettingsPage(pinning=False)
    chrome = await chrome_factory(page)

    await stop_pinning_new_tab_groups(chrome.port, timers=SYSTEM_TIMERS)

    assert page.writes == 0 and page.closed == ["SETTINGS"]
    assert _messages(loguru_records, "WARNING") == []
    assert not any("turned off" in m for m in _messages(loguru_records, "INFO"))


async def test_waits_for_the_settings_page_to_define_its_settings_api(
    chrome_factory: Callable[[SettingsPage], Awaitable[FakeChrome]],
) -> None:
    page = SettingsPage(pinning=True, not_ready=3)
    chrome = await chrome_factory(page)

    await stop_pinning_new_tab_groups(chrome.port, timers=SYSTEM_TIMERS)

    assert page.pinning is False and page.closed == ["SETTINGS"]


@pytest.mark.parametrize(
    ("page", "cause"),
    [
        pytest.param(SettingsPage(pinning=True, stuck=True), "still reads True", id="stuck"),
        pytest.param(
            SettingsPage(pinning=True, broken=True), "settingsPrivate is not available", id="throws"
        ),
        pytest.param(SettingsPage(pinning=True, not_ready=10**6), "TimeoutError", id="never-ready"),
    ],
)
async def test_a_failure_warns_once_and_still_closes_the_settings_tab(
    loguru_records: list[dict[str, Any]],
    chrome_factory: Callable[[SettingsPage], Awaitable[FakeChrome]],
    page: SettingsPage,
    cause: str,
) -> None:
    chrome = await chrome_factory(page)

    await stop_pinning_new_tab_groups(chrome.port, timers=SYSTEM_TIMERS, timeout_s=0.5)

    warnings = _messages(loguru_records, "WARNING")
    assert len(warnings) == 1 and cause in warnings[0], warnings
    assert page.closed == ["SETTINGS"]


async def test_an_unreachable_chrome_warns_and_never_raises(
    loguru_records: list[dict[str, Any]],
) -> None:
    port = port_lease.lease_ports(1, rng=random.SystemRandom())[0]

    await stop_pinning_new_tab_groups(port, timers=SYSTEM_TIMERS, timeout_s=2.0)

    warnings = _messages(loguru_records, "WARNING")
    assert len(warnings) == 1 and AUTO_PIN_PREF in warnings[0], warnings
