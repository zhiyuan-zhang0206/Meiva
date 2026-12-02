from __future__ import annotations

from collections import defaultdict
from urllib.parse import parse_qs, urlparse

import pytest
from playwright.sync_api import Page, Request

from base.sessions.tests.poll_until import poll_until
from tests.e2e.fixture_environment import E2EEnv

_CHANNEL_PATHS = {
    "/api/system": "system",
    "/api/system/all": "systemAll",
}


def _request_channel(url: str) -> str | None:
    parsed = urlparse(url)
    direct = _CHANNEL_PATHS.get(parsed.path)
    if direct is not None:
        return direct
    if parsed.path == "/api/stream":
        channels = parse_qs(parsed.query).get("channels", [""])[0].split(",")
        if "all" in channels:
            return "systemAll"
    return None


_PAGE_INIT = """(() => {
  let visible = true;
  Object.defineProperty(document, "visibilityState", {
    configurable: true, get: () => visible ? "visible" : "hidden",
  });
  window.__setTestVisible = (next) => {
    visible = next;
    document.dispatchEvent(new Event("visibilitychange"));
  };
  const NativeEventSource = window.EventSource;
  const active = new Set();
  window.__activeTestSse = () => active.size;
  window.EventSource = class extends NativeEventSource {
    constructor(url, init) {
      super(url, init);
      active.add(this);
    }
    close() {
      super.close();
      active.delete(this);
    }
  };
})()"""


def _active_count(page: Page) -> int:
    return page.evaluate("() => window.__activeTestSse()")


def _open_pages(
    e2e_env: E2EEnv,
    requests: dict[Page, list[str]],
    *,
    without_locks: bool = False,
    count: int = 3,
) -> list[Page]:
    context = e2e_env.page.context
    pages = [e2e_env.page, *(context.new_page() for _ in range(count - 1))]

    def track(page: Page) -> None:
        def on_request(request: Request) -> None:
            channel = _request_channel(request.url)
            if channel is not None:
                requests[page].append(channel)

        page.on("request", on_request)
        page.add_init_script(_PAGE_INIT)
        if without_locks:
            page.add_init_script(
                'Object.defineProperty(Navigator.prototype, "locks", '
                "{ configurable: true, get: () => undefined });"
            )

    for page in pages:
        track(page)
        page.goto(e2e_env.agent_url)
        page.wait_for_selector('[data-testid="sse-ready"]', state="attached", timeout=20_000)
    return pages


def _wait_counts(pages: list[Page], expected: list[int], what: str, *, sorted_counts: bool) -> None:
    def matches() -> tuple[bool, object]:
        for page in pages:
            page.evaluate("() => 1")
        counts = [_active_count(page) for page in pages]
        observed = sorted(counts) if sorted_counts else counts
        return observed == expected, counts

    poll_until(matches, timeout=15.0, interval=0.1, what=what)


def _assert_requests(pages: list[Page], requests: dict[Page, list[str]]) -> None:
    def delivered() -> tuple[bool, object]:
        for page in pages:
            page.evaluate("() => 1")
        observed = {
            channel: sum(requests[page].count(channel) for page in pages)
            for channel in _CHANNEL_PATHS.values()
        }
        for channel, count in observed.items():
            assert count <= 1, (
                channel,
                {index: requests[page] for index, page in enumerate(pages)},
            )
        return all(count == 1 for count in observed.values()), observed

    poll_until(delivered, timeout=15.0, interval=0.1, what="one request per SSE channel")


def _wait_total_counts(pages: list[Page], expected_total: int, what: str) -> list[int]:
    observed: list[int] = []

    def matches() -> tuple[bool, object]:
        nonlocal observed
        for page in pages:
            page.evaluate("() => 1")
        observed = [_active_count(page) for page in pages]
        return sum(observed) == expected_total, observed

    poll_until(matches, timeout=15.0, interval=0.1, what=what)
    return observed


@pytest.mark.scenario("tests.e2e.fakes.scenarios.lifecycle_idle:build")
def test_three_pages_share_sse_and_promote_on_close_and_hide(e2e_env: E2EEnv) -> None:
    requests: dict[Page, list[str]] = defaultdict(list)
    pages = _open_pages(e2e_env, requests)
    _wait_counts(pages, [0, 0, 2], "one SSE owner across three pages", sorted_counts=True)
    _assert_requests(pages, requests)

    leader = next(page for page in pages if _active_count(page) == 2)
    survivors = [page for page in pages if page is not leader]
    leader.close()
    _wait_total_counts(survivors, 2, "SSE promotion after close")
    _assert_requests(survivors, requests)
    for page in survivors:
        page.wait_for_selector('[data-testid="sse-ready"]', state="attached", timeout=10_000)

    promoted = next(page for page in survivors if _active_count(page) > 0)
    waiting = next(page for page in survivors if page is not promoted)
    promoted.evaluate("() => window.__setTestVisible(false)")
    _wait_counts([promoted, waiting], [0, 2], "SSE promotion after hide", sorted_counts=False)
    for page in [promoted, waiting]:
        page.evaluate("() => 1")
    waiting_channels = set(requests[waiting])
    assert {"system", "systemAll"}.issubset(waiting_channels), {
        "promoted": requests[promoted],
        "waiting": requests[waiting],
    }

    promoted.evaluate("() => window.__setTestVisible(true)")
    promoted.wait_for_selector('[data-testid="sse-ready"]', state="attached", timeout=10_000)
    assert (_active_count(promoted), _active_count(waiting)) == (0, 2)


@pytest.mark.scenario("tests.e2e.fakes.scenarios.lifecycle_idle:build")
def test_without_web_locks_keeps_per_page_streams_and_navigation(e2e_env: E2EEnv) -> None:
    requests: dict[Page, list[str]] = defaultdict(list)
    pages = _open_pages(e2e_env, requests, without_locks=True, count=2)
    _wait_counts(pages, [2, 2], "two independent fallback stream sets", sorted_counts=False)
    for page in pages:
        _assert_requests([page], requests)

    navigated = pages[0]
    open_context = navigated.get_by_role("button", name="Open context panel")
    if open_context.count() > 0:
        open_context.first.click()
    navigated.get_by_role("button", name="Open inspector").first.click()
    navigated.get_by_role("link", name="Open run timeline").first.click()
    navigated.wait_for_url("**/insights/run/*")
    navigated.wait_for_selector('[data-testid="sse-ready"]', state="attached", timeout=10_000)
    _wait_counts(
        pages, [1, 2], "fallback global streams survive route navigation", sorted_counts=False
    )

    navigated.go_back()
    navigated.wait_for_selector('[data-testid="sse-ready"]', state="attached", timeout=10_000)
    _wait_counts(pages, [2, 2], "fallback detail stream returns after back", sorted_counts=False)
