"""Isolated browser pages whose console and page errors fail the test that opened them."""

from __future__ import annotations

import re
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, field

from playwright.sync_api import Browser, ConsoleMessage, Page, ViewportSize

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
