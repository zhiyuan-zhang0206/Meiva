"""Isolated browser pages whose console and page errors fail the test that opened them."""

from __future__ import annotations

import re
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Protocol

from playwright.sync_api import Browser, ConsoleMessage, Locator, Page, ViewportSize, expect

from .mock_state import MockClusterState

DESKTOP: ViewportSize = {"width": 1440, "height": 900}
MOBILE: ViewportSize = {"width": 390, "height": 844}


@dataclass(slots=True)
class ErrorRecorder:
    """Collects what a page reports as an error; a test names the ones it provokes."""

    console_errors: list[str] = field(default_factory=list)
    page_errors: list[str] = field(default_factory=list)
    expected_console_patterns: list[re.Pattern[str]] = field(default_factory=list)

    def allow_console(self, pattern: str) -> None:
        self.expected_console_patterns.append(re.compile(pattern, re.IGNORECASE))

    def assert_clean(self) -> None:
        assert not self.page_errors, f"Uncaught page errors: {self.page_errors}"
        unexpected = [
            msg
            for msg in self.console_errors
            if not any(pattern.search(msg) for pattern in self.expected_console_patterns)
        ]
        assert not unexpected, f"Unexpected console errors: {unexpected}"


@contextmanager
def recorded_page(
    browser: Browser, viewport: ViewportSize, *, touch: bool = False
) -> Generator[tuple[Page, ErrorRecorder]]:
    """Open a page in its own context; `touch` makes it a phone, not a narrow window."""
    context = browser.new_context(
        viewport=viewport, accept_downloads=True, has_touch=touch, is_mobile=touch
    )
    page = context.new_page()
    recorder = ErrorRecorder()

    def on_console(message: ConsoleMessage) -> None:
        if message.type == "error":
            recorder.console_errors.append(message.text)

    page.on("console", on_console)
    page.on("pageerror", lambda error: recorder.page_errors.append(str(error)))
    try:
        yield page, recorder
    finally:
        context.close()
    recorder.assert_clean()


def expect_on_top(target: Locator) -> None:
    """Visible to the user: in the viewport and not under a drawer, sheet or bar."""
    expect(target).to_be_in_viewport(timeout=10_000)
    target.evaluate(
        """async (el) => {
            const deadline = performance.now() + 5000;
            for (;;) {
                const box = el.getBoundingClientRect();
                const top = document.elementFromPoint(
                    box.left + box.width / 2, box.top + box.height / 2);
                if (top && (el.contains(top) || top.contains(el))) return;
                if (performance.now() > deadline) {
                    throw new Error(`Covered by ${top ? top.outerHTML.slice(0, 200) : "nothing"}`);
                }
                await new Promise(requestAnimationFrame);
            }
        }"""
    )


@contextmanager
def answered(page: Page, route: str) -> Generator[None]:
    """Leave the block once the host has answered the POST made in it.

    The page shows a send or an answer before the host has it, so what the page shows does not say
    that the host's record is there to read.
    """
    with page.expect_response(
        lambda response: (
            response.request.method == "POST" and response.url.partition("?")[0].endswith(route)
        )
    ):
        yield


def alerts(page: Page) -> Locator:
    """Next's own, always empty, route announcer is an alert too."""
    return page.locator('[role="alert"]:not(#__next-route-announcer__)')


class _DevTools(Protocol):
    """A Chrome session: Playwright itself has no touch that lasts."""

    def send(self, method: str, params: dict[str, object], /) -> object: ...
    def detach(self) -> None: ...


def _devtools(session: _DevTools) -> _DevTools:
    """Playwright's session with the types it leaves out."""
    return session


@dataclass(frozen=True, slots=True)
class Journey:
    """One user at one screen."""

    page: Page
    state: MockClusterState
    origin: str
    recorder: ErrorRecorder
    phone: bool

    def open(self, query: str) -> None:
        _ = self.page.goto(f"{self.origin}/{query}", wait_until="domcontentloaded")

    def press(self, target: Locator) -> None:
        if self.phone:
            target.tap()
        else:
            target.click()

    def send(self, text: str | None = None) -> None:
        """Send the text, or what the composer holds, and wait for the host's answer."""
        if text is not None:
            self.page.get_by_test_id("composer-input").fill(text)
        with answered(self.page, "/inbox"):
            self.press(self.page.get_by_test_id("composer-send"))

    def expect_agent(self, alias: str, label: str, message: str) -> None:
        """The address, the bar and the messages all name one Agent, and nothing covers them."""
        expect(self.page).to_have_url(f"{self.origin}/?agent_id={alias}", timeout=15_000)
        expect(self.page.locator("header").get_by_text(label)).to_be_visible(timeout=10_000)
        expect_on_top(self.page.get_by_text(message, exact=True))
        expect_on_top(self.page.get_by_test_id("composer-input"))

    def open_drawer(self) -> None:
        """Bring the Agent list on screen; a desktop always shows it."""
        if self.phone:
            self.press(self.page.get_by_role("button", name="Open sidebar"))
            expect(self.page.get_by_role("button", name="Close sidebar")).to_be_visible()

    def open_menu(self, row_name: str) -> Locator:
        """Open the menu of a row in the list: a right click, or a long press on a phone."""
        row = self.page.get_by_role("button", name=row_name)
        expect_on_top(row)
        menu = self.page.get_by_role("menu")
        if not self.phone:
            row.click(button="right")
            expect(menu).to_be_visible()
            return menu
        box = row.bounding_box()
        assert box is not None
        finger = {"x": box["x"] + box["width"] / 2, "y": box["y"] + box["height"] / 2}
        touch = _devtools(self.page.context.new_cdp_session(self.page))
        _ = touch.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": [finger]})
        expect(menu).to_be_visible()
        _ = touch.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
        touch.detach()
        expect(menu).to_be_visible()
        return menu

    def expect_drawer_closed(self) -> None:
        if self.phone:
            expect(self.page.get_by_role("button", name="Close sidebar")).to_have_count(0)

    def choose(self, row_name: str) -> None:
        row = self.page.get_by_role("button", name=row_name)
        if self.phone:
            expect(row).to_have_count(0)
        self.open_drawer()
        self.choose_shown(row_name)

    def choose_shown(self, row_name: str) -> None:
        """Choose from the list that is on screen already."""
        row = self.page.get_by_role("button", name=row_name)
        expect_on_top(row)
        self.press(row)
        self.expect_drawer_closed()
