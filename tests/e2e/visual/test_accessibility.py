from playwright.sync_api import Browser

from tests.e2e._ports import FRONTEND_URL
from tests.e2e.visual.stubbed_home import new_context, open_page


def test_first_tab_focuses_skip_link_to_main_content(
    frontend_proc: None,
    playwright_browser: Browser,
) -> None:
    with new_context(playwright_browser, 1280) as context:
        page = open_page(context, FRONTEND_URL, "/", stub_api=True, reconnect_sse=False)
        page.locator("#main-content").wait_for(state="attached", timeout=20_000)

        page.keyboard.press("Tab")

        skip_link = page.locator('a[href="#main-content"]')
        assert skip_link.evaluate("element => document.activeElement === element")
        box = skip_link.bounding_box()
        assert box is not None
        assert box["width"] > 1
