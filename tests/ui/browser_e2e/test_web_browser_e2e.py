"""Real-Chromium Playwright E2E regression suite against built `ui/web` + real `file_stream()`."""

from __future__ import annotations

import json
import re
import time
from collections.abc import Generator
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from playwright.sync_api import (
    Browser,
    FrameLocator,
    Page,
    Request,
    ViewportSize,
    expect,
    sync_playwright,
)
from pydantic import TypeAdapter

from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from meiva_meta_harness.browser_http.html_bridge import HTML_BRIDGE

from .mock_state import (
    BUSY_AGENT_ID,
    DASHBOARD_HTML,
    DASHBOARD_HTML_PATH,
    HOME_NOTES_DIR,
    IDLE_AGENT_ID,
    MALICIOUS_HTML_PATH,
    NODE_ID,
    SOURCE_FILE_PATH,
    TO_USER_PATH,
)
from .server import BrowserE2EHarness, start_harness

_REPO_ROOT = Path(__file__).resolve().parents[3]
_VIEWPORT: ViewportSize = {"width": 1440, "height": 900}


_BACKGROUNDS = TypeAdapter(dict[str, str | None])


def _sent_quote(body: dict[str, object]) -> dict[str, object]:
    raw = body.get("quote")
    assert is_object_dict(raw), body
    return raw


@dataclass(slots=True)
class _ErrorRecorder:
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


@pytest.fixture
def e2e_session(
    e2e_harness: BrowserE2EHarness,
    chromium_browser: Browser,
) -> Generator[tuple[Page, BrowserE2EHarness, _ErrorRecorder]]:
    e2e_harness.state.reset()
    context = chromium_browser.new_context(viewport=_VIEWPORT, accept_downloads=True)
    page = context.new_page()
    recorder = _ErrorRecorder()
    page.on(
        "console",
        lambda msg: recorder.console_errors.append(msg.text) if msg.type == "error" else None,
    )
    page.on("pageerror", lambda err: recorder.page_errors.append(str(err)))
    try:
        yield page, e2e_harness, recorder
    finally:
        context.close()
    recorder.assert_clean()


def _open_idle_agent(page: Page, origin: str) -> None:
    page.goto(f"{origin}/", wait_until="domcontentloaded")
    idle_row = page.get_by_role("button", name="#101 · Idle Worker")
    expect(idle_row).to_be_visible(timeout=15_000)
    idle_row.click()
    expect(idle_row).to_have_attribute("aria-current", "true")


def _open_context_panel(page: Page) -> None:
    toggle = page.get_by_test_id("context-panel-toggle")
    if toggle.count() > 0 and toggle.is_visible():
        toggle.click()
    expect(page.get_by_role("tablist", name="Workbench tabs")).to_be_visible(timeout=10_000)


def _open_workspace_file(page: Page, folder: str, filename: str) -> None:
    _open_context_panel(page)
    page.get_by_role("tab", name="Files").click()
    tree = page.get_by_role("tree", name="Path")
    expect(tree).to_be_visible(timeout=10_000)
    folder_btn = tree.get_by_role("button", name=folder, exact=True)
    expect(folder_btn).to_be_visible(timeout=10_000)
    folder_btn.click()
    file_btn = tree.get_by_role("button", name=filename, exact=True)
    expect(file_btn).to_be_visible(timeout=10_000)
    file_btn.click()


def _assert_popover_clamped(page: Page) -> None:
    popover = page.get_by_test_id("quote-selection-popover")
    expect(popover).to_be_visible(timeout=10_000)
    box = popover.bounding_box()
    assert box is not None
    assert box["x"] >= 0, box
    assert box["y"] >= 0, box
    assert box["x"] + box["width"] <= _VIEWPORT["width"], box
    assert box["y"] + box["height"] <= _VIEWPORT["height"], box


def _select_text_in_locator(page: Page, selector: str) -> str:
    selected = object_of(
        page.evaluate,
        """(sel) => {
            const el = document.querySelector(sel);
            if (!el) throw new Error("Missing element: " + sel);
            el.scrollIntoView({ block: "center" });
            const range = document.createRange();
            range.selectNodeContents(el);
            const selection = window.getSelection();
            selection.removeAllRanges();
            selection.addRange(range);
            document.dispatchEvent(new Event("selectionchange"));
            return selection.toString().trim();
        }""",
        selector,
    )
    assert isinstance(selected, str) and selected
    return selected


def test_to_user_markdown_quote_roundtrip_and_jump_back(
    e2e_session: tuple[Page, BrowserE2EHarness, _ErrorRecorder],
) -> None:
    page, harness, _ = e2e_session
    _open_idle_agent(page, harness.origin)
    _open_context_panel(page)

    expect(page.get_by_test_id("document-content")).to_be_visible(timeout=10_000)
    expect(page.get_by_test_id("document-content")).to_contain_text("Release Summary")

    _select_text_in_locator(page, '[data-testid="document-content"] h1')
    _assert_popover_clamped(page)
    page.get_by_role("button", name="Quote selection").click()

    composer_quote = page.get_by_test_id("composer-quote")
    expect(composer_quote).to_be_visible()
    expect(composer_quote).to_contain_text(f"Quoted · {TO_USER_PATH}")
    expect(composer_quote).to_contain_text("Release Summary")

    page.get_by_test_id("composer-input").fill("Explain this summary")
    page.get_by_test_id("composer-send").click()

    sent_button = page.get_by_role("button", name=f"Quoted · {TO_USER_PATH}")
    expect(sent_button).to_be_visible(timeout=10_000)
    assert harness.state.inbox_requests
    _, sent_body = harness.state.inbox_requests[-1]
    quote = _sent_quote(sent_body)
    assert quote["kind"] == "file"
    assert quote["path"] == TO_USER_PATH

    page.get_by_role("tab", name="Files").click()
    expect(page.get_by_test_id("files-empty-state")).to_be_visible()
    sent_button.click()
    expect(page.get_by_test_id("document-content")).to_be_visible(timeout=10_000)
    expect(page.get_by_test_id("document-content")).to_contain_text("Release Summary")


def test_source_code_file_quote_with_line_range_highlights_lines(
    e2e_session: tuple[Page, BrowserE2EHarness, _ErrorRecorder],
) -> None:
    page, harness, _ = e2e_session
    _open_idle_agent(page, harness.origin)
    _open_workspace_file(page, "src", "app.py")

    code_body = page.get_by_test_id("workspace-code-content")
    expect(code_body).to_be_visible(timeout=10_000)

    page.evaluate(
        """() => {
            const start = document.querySelector('[data-line-number="6"] [data-code-line]');
            const end = document.querySelector('[data-line-number="8"] [data-code-line]');
            if (!start || !end) throw new Error("Code lines missing");
            start.scrollIntoView({ block: "center" });
            const range = document.createRange();
            range.setStart(start, 0);
            range.setEnd(end, end.childNodes.length);
            const sel = window.getSelection();
            sel.removeAllRanges();
            sel.addRange(range);
            document.dispatchEvent(new Event("selectionchange"));
        }"""
    )
    _assert_popover_clamped(page)
    page.get_by_role("button", name="Quote selection").click()

    expected_label = f"Quoted · {SOURCE_FILE_PATH}#L6-L8"
    composer_quote = page.get_by_test_id("composer-quote")
    expect(composer_quote).to_be_visible()
    expect(composer_quote).to_contain_text(expected_label)

    page.get_by_test_id("composer-input").fill("Review compute_score")
    page.get_by_test_id("composer-send").click()

    sent_button = page.get_by_role("button", name=expected_label)
    expect(sent_button).to_be_visible(timeout=10_000)
    _, sent_body = harness.state.inbox_requests[-1]
    assert _sent_quote(sent_body)["line_range"] == "L6-L8"

    page.get_by_role("button", name="Close app.py").click()
    page.get_by_test_id("context-panel-collapse").click()
    expect(page.get_by_test_id("workspace-file-view")).to_have_count(0)

    sent_button.click()
    expect(page.get_by_test_id("file-line-range-badge")).to_have_text("#L6-8", timeout=10_000)
    for line_number in (6, 7, 8):
        line_el = page.locator(f'[data-line-number="{line_number}"]')
        expect(line_el).to_have_class(re.compile(r"border-primary"))
    expect(page.locator('[data-line-number="5"]')).not_to_have_class(re.compile(r"border-primary"))


def _select_html_summary(frame: FrameLocator) -> None:
    frame.locator("#summary-text").evaluate(
        """(el) => {
            const range = document.createRange();
            range.selectNodeContents(el);
            const sel = window.getSelection();
            sel.removeAllRanges();
            sel.addRange(range);
            document.dispatchEvent(new Event("selectionchange"));
            document.dispatchEvent(new MouseEvent("mouseup", { bubbles: true }));
        }"""
    )


def _assert_strict_main_csp(main_csp: str) -> None:
    script_src = next(
        (part.strip() for part in main_csp.split(";") if part.strip().startswith("script-src ")),
        "",
    )
    assert "'nonce-" in script_src and "'strict-dynamic'" in script_src, main_csp
    assert "'unsafe-inline'" not in script_src and "'unsafe-eval'" not in script_src, main_csp


def _assert_malicious_html_isolated(
    page: Page,
    harness: BrowserE2EHarness,
    recorder: _ErrorRecorder,
) -> None:
    # Negative malicious HTML probe: the preview prefix excludes the main API.
    recorder.allow_console(
        r"content security policy|connect-src|failed to fetch|refused to connect"
    )
    tree = page.get_by_role("tree", name="Path")
    tree.get_by_role("button", name=Path(MALICIOUS_HTML_PATH).name, exact=True).click()
    malicious_frame = page.frame_locator('[data-testid="workspace-html"]')
    probe_el = malicious_frame.locator("#probe-result")
    expect(probe_el).not_to_have_text("pending", timeout=10_000)
    probe = object_of(json.loads, probe_el.inner_text())
    assert is_object_dict(probe), probe
    assert probe["origin"] == "null", probe
    assert probe["parentBlocked"] is True, probe
    assert probe["cookieBlocked"] is True, probe
    assert probe["fetchBlocked"] is True, probe
    assert probe["nestedSpoofSent"] is True, probe
    assert harness.state.api_agents_calls == 0
    page.wait_for_timeout(150)
    expect(page.get_by_test_id("quote-selection-popover")).to_have_count(0)


def _open_dashboard_preview(page: Page) -> None:
    with page.expect_response(
        lambda resp: "/api/preview/" in resp.url and DASHBOARD_HTML_PATH in resp.url
    ) as preview_resp_info:
        _open_workspace_file(page, "reports", "dashboard.html")
    preview_resp = preview_resp_info.value
    assert preview_resp.status == 200
    assert preview_resp.headers["etag"].endswith('-preview-v2"')
    prefix = preview_resp.url.partition(DASHBOARD_HTML_PATH)[0]
    assert f"connect-src {prefix};" in preview_resp.headers["content-security-policy"]
    assert "sandbox allow-scripts" in preview_resp.headers["content-security-policy"]


def test_html_preview_postmessage_quote_and_security_isolation(
    e2e_session: tuple[Page, BrowserE2EHarness, _ErrorRecorder],
) -> None:
    page, harness, recorder = e2e_session
    _assert_strict_main_csp(harness.main_csp)
    _open_idle_agent(page, harness.origin)
    _open_dashboard_preview(page)

    iframe = page.get_by_test_id("workspace-html")
    expect(iframe).to_be_visible(timeout=10_000)
    expect(iframe).to_have_attribute(
        "sandbox",
        "allow-scripts allow-forms allow-popups allow-popups-to-escape-sandbox",
    )
    frame = page.frame_locator('[data-testid="workspace-html"]')
    expect(frame.locator("#counter-val")).to_have_text("0", timeout=10_000)
    frame.locator("#counter-btn").click()
    frame.locator("#counter-btn").click()
    expect(frame.locator("#counter-val")).to_have_text("2")

    # Refresh on an unchanged HTML file keeps the live grant, src, and iframe JS state.
    src_before = iframe.get_attribute("src")
    assert src_before is not None
    preview_token_requests: list[str] = []

    def _record_preview_token(req: Request) -> None:
        if "/files/preview-token" in req.url:
            preview_token_requests.append(req.url)

    page.on("request", _record_preview_token)
    try:
        with page.expect_response(
            lambda resp: (
                "/files/content" in resp.url
                and parse_qs(urlsplit(resp.url).query).get("path") == [DASHBOARD_HTML_PATH]
            )
        ) as refresh_resp:
            page.get_by_test_id("file-refresh-button").click()
        assert refresh_resp.value.status == 200
        page.wait_for_timeout(150)
    finally:
        page.remove_listener("request", _record_preview_token)
    assert preview_token_requests == [], preview_token_requests
    assert iframe.get_attribute("src") == src_before
    expect(frame.locator("#counter-val")).to_have_text("2")

    # Select text inside the opaque-origin iframe -> bridge posts meiva:html-selection to parent.
    _select_html_summary(frame)
    _assert_popover_clamped(page)
    page.get_by_role("button", name="Quote selection").click()

    composer_quote = page.get_by_test_id("composer-quote")
    expect(composer_quote).to_be_visible()
    expect(composer_quote).to_contain_text(f"Quoted · {DASHBOARD_HTML_PATH}")
    expect(composer_quote).to_contain_text("Throughput improved steadily")
    deadline = time.monotonic() + 3.0
    remaining = ""
    while time.monotonic() < deadline:
        remaining = object_of(
            frame.locator("body").evaluate,
            "() => window.getSelection()?.toString() ?? ''",
        )
        assert isinstance(remaining, str), remaining
        if remaining == "":
            break
        page.wait_for_timeout(50)
    assert remaining == "", f"Expected iframe selection to clear, got {remaining!r}"

    # Spoofed postMessage from parent window (wrong event.source) must be ignored.
    page.evaluate(
        """() => {
            window.postMessage({
                type: "meiva:html-selection",
                text: "SPOOFED_SELECTION",
                rect: { left: 20, top: 20, right: 160, bottom: 40, width: 140, height: 20 },
            }, "*");
        }"""
    )
    page.wait_for_timeout(150)
    expect(page.get_by_test_id("quote-selection-popover")).to_have_count(0)
    _assert_malicious_html_isolated(page, harness, recorder)


def test_agent_fork_ui_idle_immediate_and_running_scheduled(
    e2e_session: tuple[Page, BrowserE2EHarness, _ErrorRecorder],
) -> None:
    page, harness, _ = e2e_session
    _open_idle_agent(page, harness.origin)

    # 1) Idle agent -> Fork (201) -> navigates to forked child.
    idle_row = page.get_by_role("button", name="#101 · Idle Worker")
    idle_row.click(button="right")
    fork_item = page.get_by_role("menuitem", name="Fork", exact=True)
    expect(fork_item).to_be_visible(timeout=5_000)
    fork_item.click()

    idle_dialog = page.get_by_role("dialog", name="Fork #101 · Idle Worker")
    expect(idle_dialog).to_be_visible()
    idle_dialog.get_by_label("Fork label").fill("Branch B")
    idle_dialog.get_by_label("Initial prompt").fill("Continue from here")
    idle_dialog.get_by_role("button", name="Fork", exact=True).click()

    forked_row = page.get_by_role("button", name="#103 · Branch B")
    expect(forked_row).to_be_visible(timeout=10_000)
    expect(forked_row).to_have_attribute("aria-current", "true")
    assert harness.state.fork_requests[0] == (
        IDLE_AGENT_ID,
        {"label": "Branch B", "prompt": "Continue from here"},
    )

    # 2) Running agent -> Fork (at turn end) (202 scheduled) -> toast feedback, no navigation.
    busy_row = page.get_by_role("button", name="#102 · Busy Worker")
    busy_row.click(button="right")
    scheduled_item = page.get_by_role("menuitem", name="Fork (at turn end)", exact=True)
    expect(scheduled_item).to_be_visible(timeout=5_000)
    scheduled_item.click()

    busy_dialog = page.get_by_role("dialog", name="Fork #102 · Busy Worker")
    expect(busy_dialog).to_be_visible()
    expect(busy_dialog).to_contain_text("Runs automatically when the current turn ends.")
    busy_dialog.get_by_label("Fork label").fill("Busy Branch")
    busy_dialog.get_by_role("button", name="Schedule fork").click()

    expect(page.get_by_text("Fork scheduled for the end of the current turn")).to_be_visible(
        timeout=10_000
    )
    expect(forked_row).to_have_attribute("aria-current", "true")
    assert harness.state.fork_requests[1] == (BUSY_AGENT_ID, {"label": "Busy Branch"})


def test_status_panel_anti_429_zero_auto_refresh_storm(
    e2e_session: tuple[Page, BrowserE2EHarness, _ErrorRecorder],
) -> None:
    page, harness, recorder = e2e_session
    _open_idle_agent(page, harness.origin)

    status_btn = page.get_by_role("button", name="Status")
    status_btn.click()
    expect(page.get_by_text("Codex")).to_be_visible(timeout=10_000)
    expect(page.get_by_test_id("status-host-activity")).to_be_visible()

    # Repeatedly close/reopen, change time window, and switch agents: zero auto refreshes.
    page.keyboard.press("Escape")
    status_btn.click()
    window_select = page.get_by_label("Status time window")
    window_select.select_option("168")
    window_select.select_option("1")
    page.keyboard.press("Escape")
    page.get_by_role("button", name="#102 · Busy Worker").click()
    page.get_by_role("button", name="#101 · Idle Worker").click()
    status_btn.click()
    expect(page.get_by_text("Codex")).to_be_visible(timeout=10_000)
    assert harness.state.balance_refresh_calls == 0

    # Manual refresh fires exactly once.
    refresh_btn = page.get_by_role("button", name="Refresh balances")
    with page.expect_response("**/api/status/balances/refresh*") as ok_resp:
        refresh_btn.click()
    assert ok_resp.value.status == 200
    assert harness.state.balance_refresh_calls == 1

    # On 429, zero retry storm occurs even across wait and panel reopen.
    harness.state.balance_refresh_status = 429
    recorder.allow_console(r"status of 429")
    with page.expect_response("**/api/status/balances/refresh*") as rate_resp:
        refresh_btn.click()
    assert rate_resp.value.status == 429
    page.wait_for_timeout(500)
    page.keyboard.press("Escape")
    status_btn.click()
    page.wait_for_timeout(300)
    assert harness.state.balance_refresh_calls == 2


def _assert_preview_response(
    client: httpx.Client,
    preview_url: str,
    expected_preview: bytes,
) -> str:
    preview = client.get(preview_url)
    assert preview.status_code == 200
    preview_etag = preview.headers["etag"]
    assert preview_etag.endswith('-preview-v2"')
    assert "sandbox allow-scripts" in preview.headers["content-security-policy"]
    prefix = preview_url.partition(DASHBOARD_HTML_PATH)[0]
    assert f"connect-src {prefix};" in preview.headers["content-security-policy"]
    assert preview.headers["content-disposition"] == "inline"
    assert preview.headers["x-content-type-options"] == "nosniff"
    assert preview.headers["cross-origin-resource-policy"] == "same-origin"
    assert preview.content == expected_preview
    return preview_etag


def _assert_download_response(
    client: httpx.Client,
    media_url: str,
    raw_bytes: bytes,
    preview_etag: str,
) -> None:
    download = client.get(
        media_url, params={"path": DASHBOARD_HTML_PATH, "host": NODE_ID, "download": "1"}
    )
    assert download.status_code == 200
    download_etag = download.headers["etag"]
    assert download_etag != preview_etag
    assert "-preview-v2" not in download_etag
    assert "content-security-policy" not in download.headers
    assert download.headers["content-disposition"].startswith("attachment;")
    assert download.content == raw_bytes
    assert HTML_BRIDGE not in download.content


def _assert_range_and_etag(
    client: httpx.Client,
    preview_url: str,
    preview_etag: str,
    expected_preview: bytes,
) -> None:
    assert client.get(preview_url, headers={"If-None-Match": preview_etag}).status_code == 304

    partial = client.get(preview_url, headers={"Range": "bytes=0-63", "If-Range": preview_etag})
    assert partial.status_code == 206
    assert partial.headers["content-range"] == f"bytes 0-63/{len(expected_preview)}"
    assert partial.content == expected_preview[:64]

    stale_range = client.get(preview_url, headers={"Range": "bytes=0-31", "If-Range": '"stale"'})
    assert stale_range.status_code == 200
    assert stale_range.content == expected_preview
    assert client.get(preview_url, headers={"Range": "bytes=999999-"}).status_code == 416


def test_html_preview_download_raw_bytes_and_range_206(
    e2e_session: tuple[Page, BrowserE2EHarness, _ErrorRecorder],
) -> None:
    page, harness, _ = e2e_session
    raw_bytes = DASHBOARD_HTML.encode("utf-8")
    expected_preview = raw_bytes + HTML_BRIDGE
    media_url = f"{harness.origin}/api/agents/{IDLE_AGENT_ID}/files/media"

    with httpx.Client(trust_env=False, timeout=10.0) as client:
        issue = client.post(
            f"{harness.origin}/api/agents/{IDLE_AGENT_ID}/files/preview-token",
            params={"host": NODE_ID},
            json={"path": DASHBOARD_HTML_PATH},
        )
        preview_url = (
            harness.origin + TypeAdapter(dict[str, str]).validate_json(issue.content)["url"]
        )
        preview_etag = _assert_preview_response(client, preview_url, expected_preview)
        _assert_download_response(client, media_url, raw_bytes, preview_etag)
        _assert_range_and_etag(client, preview_url, preview_etag, expected_preview)

    # Verify clicking the UI Download button returns unmodified raw bytes as well.
    _open_idle_agent(page, harness.origin)
    _open_workspace_file(page, "reports", "dashboard.html")
    expect(page.get_by_test_id("file-download-button")).to_be_visible(timeout=10_000)
    with page.expect_download() as download_info:
        page.get_by_test_id("file-download-button").click()
    downloaded_path = download_info.value.path()
    assert downloaded_path is not None
    assert Path(downloaded_path).read_bytes() == raw_bytes


_FORBIDDEN_URL_PARAMS = frozenset({"view", "lines", "view_scope", "view_source", "view_via"})


def _assert_clean_workspace_url(page: Page) -> None:
    params = parse_qs(urlsplit(page.url).query, keep_blank_values=True)
    leaked = sorted(_FORBIDDEN_URL_PARAMS.intersection(params))
    assert not leaked, f"Forbidden query params leaked in URL {page.url!r}: {leaked}"


def _ensure_file_tree_open(page: Page) -> None:
    tree = page.get_by_role("tree", name="Path")
    if tree.count() > 0 and tree.is_visible():
        return
    show_btn = page.get_by_role("button", name="Show file tree")
    expect(show_btn).to_be_visible(timeout=10_000)
    show_btn.click()
    expect(tree).to_be_visible(timeout=10_000)


def test_workbench_navigation_history_dedup_and_silent_questions_failure(
    e2e_session: tuple[Page, BrowserE2EHarness, _ErrorRecorder],
) -> None:
    page, harness, recorder = e2e_session
    harness.state.fail_questions = True
    recorder.allow_console(r"status of 503|questions unavailable")

    _open_idle_agent(page, harness.origin)
    _open_context_panel(page)

    tablist = page.get_by_role("tablist", name="Workbench tabs")
    expect(tablist).to_be_visible(timeout=10_000)
    expect(page.get_by_role("button", name="Hide workbench")).to_be_visible()
    expect(page.get_by_text("Could not load pending questions.")).to_have_count(0)
    expect(page.get_by_role("tab", name="Questions")).to_have_count(0)

    # Open src/app.py from the to_user.md link (synthesized host-doc: source_item_id).
    doc = page.get_by_test_id("document-content")
    expect(doc).to_be_visible(timeout=10_000)
    doc.get_by_role("link", name="Source file").click()
    expect(page.get_by_test_id("workspace-code-content")).to_be_visible(timeout=10_000)
    _assert_clean_workspace_url(page)

    # Re-open the same file from the File Tree -> host-doc: dedup leaves exactly 1 app.py tab.
    _ensure_file_tree_open(page)
    tree = page.get_by_role("tree", name="Path")
    app_btn = tree.get_by_role("button", name="app.py", exact=True)
    expect(app_btn).to_be_visible(timeout=10_000)
    app_btn.click()
    expect(page.get_by_test_id("workspace-code-content")).to_be_visible(timeout=10_000)
    expect(tablist.get_by_role("tab", name="app.py", exact=True)).to_have_count(1)
    _assert_clean_workspace_url(page)

    # Switch to reports/dashboard.html directly in the open tree (no intermediate Files tab push).
    tree.get_by_role("button", name="reports", exact=True).click()
    tree.get_by_role("button", name="dashboard.html", exact=True).click()
    expect(page.get_by_test_id("workspace-html")).to_be_visible(timeout=10_000)
    _assert_clean_workspace_url(page)

    # Native history back/forward and reload restore the active file without polluting the URL.
    page.go_back()
    expect(page.get_by_test_id("workspace-code-content")).to_be_visible(timeout=10_000)
    _assert_clean_workspace_url(page)

    page.go_forward()
    expect(page.get_by_test_id("workspace-html")).to_be_visible(timeout=10_000)
    _assert_clean_workspace_url(page)

    page.reload(wait_until="domcontentloaded")
    expect(page.get_by_test_id("workspace-html")).to_be_visible(timeout=15_000)
    _assert_clean_workspace_url(page)

    # Files tab empty state copy stays exact.
    page.get_by_role("tab", name="Files").click()
    empty_state = page.get_by_test_id("files-empty-state")
    expect(empty_state).to_be_visible(timeout=10_000)
    expect(empty_state).to_have_text("Select a file to view")
    expect(page.get_by_text("Could not load pending questions.")).to_have_count(0)


def test_workbench_directory_links_parent_tab_and_home_tree_sync(
    e2e_session: tuple[Page, BrowserE2EHarness, _ErrorRecorder],
) -> None:
    page, harness, recorder = e2e_session
    # Bare `./subdir` probes content first and intentionally receives HTTP 400 (file_is_directory).
    recorder.allow_console(r"status of 400 \(Bad Request\)")
    _open_idle_agent(page, harness.origin)
    _open_context_panel(page)

    tablist = page.get_by_role("tablist", name="Workbench tabs")
    doc = page.get_by_test_id("document-content")
    expect(doc).to_be_visible(timeout=10_000)

    # 1) Trailing-slash directory link opens the directory view; clicking ".." opens "Workspace" tab.
    doc.get_by_role("link", name="Subdir with slash").click()
    dir_view = page.get_by_test_id("workspace-dir-view")
    expect(dir_view).to_be_visible(timeout=10_000)
    expect(dir_view.get_by_role("button", name="readme.md")).to_be_visible()
    _assert_clean_workspace_url(page)

    dir_view.get_by_test_id("dir-parent-row").click()
    expect(tablist.get_by_role("tab", name="Workspace", exact=True)).to_be_visible(timeout=10_000)
    expect(dir_view.get_by_role("button", name="subdir")).to_be_visible()

    # 2) Bare directory link (no trailing slash) falls back via file_is_directory to dir view.
    page.get_by_role("tab", name="Shared context").click()
    expect(doc).to_be_visible(timeout=10_000)
    doc.get_by_role("link", name="Subdir without slash").click()
    expect(dir_view).to_be_visible(timeout=10_000)
    expect(dir_view.get_by_role("button", name="readme.md")).to_be_visible()

    # 3) External `~` directory link switches breadcrumb & File Tree root to `~`, and child click keeps sync.
    page.get_by_role("tab", name="Shared context").click()
    expect(doc).to_be_visible(timeout=10_000)
    doc.get_by_role("link", name="Home dir").click()
    expect(dir_view).to_be_visible(timeout=10_000)
    expect(dir_view.get_by_role("button", name="nested")).to_be_visible()
    _ensure_file_tree_open(page)
    expect(page.get_by_test_id("file-tree-root-label")).to_have_text("~", timeout=10_000)
    expect(page.get_by_test_id("path-prefix")).to_contain_text("~")

    dir_view.get_by_role("button", name="nested").click()
    expect(dir_view.get_by_role("button", name="guide.md")).to_be_visible(timeout=10_000)
    dir_view.get_by_role("button", name="guide.md").click()
    expect(page.get_by_test_id("workspace-file-view")).to_contain_text(
        "External Guide", timeout=10_000
    )
    expect(page.get_by_test_id("file-tree-root-label")).to_have_text("~")
    expect(page.get_by_test_id("path-prefix")).to_contain_text(HOME_NOTES_DIR)
    tree = page.get_by_role("tree", name="Path")
    selected_item = tree.locator('li[role="treeitem"][aria-selected="true"]')
    expect(selected_item).to_be_visible(timeout=10_000)
    expect(selected_item).to_contain_text("guide.md")
    _assert_clean_workspace_url(page)


def test_dark_mode_html_iframe_transparent_and_sandboxed(
    e2e_session: tuple[Page, BrowserE2EHarness, _ErrorRecorder],
) -> None:
    page, harness, _ = e2e_session
    page.emulate_media(color_scheme="dark")
    _open_idle_agent(page, harness.origin)
    expect(page.locator("html")).to_have_class(re.compile(r"\bdark\b"), timeout=10_000)

    _open_dashboard_preview(page)
    iframe = page.get_by_test_id("workspace-html")
    expect(iframe).to_be_visible(timeout=10_000)
    expect(iframe).not_to_have_class(re.compile(r"\bbg-white\b"))
    expect(iframe).to_have_attribute(
        "sandbox",
        "allow-scripts allow-forms allow-popups allow-popups-to-escape-sandbox",
    )

    backgrounds = _BACKGROUNDS.validate_python(
        object_of(
            page.evaluate,
            """() => {
                const iframe = document.querySelector('[data-testid="workspace-html"]');
                const container = document.querySelector('[data-testid="workspace-file-view"]');
                return {
                    iframeBg: iframe ? getComputedStyle(iframe).backgroundColor : null,
                    containerBg: container ? getComputedStyle(container).backgroundColor : null,
                };
            }""",
        )
    )
    assert backgrounds["iframeBg"] is not None
    assert backgrounds["containerBg"] is not None
    assert backgrounds["iframeBg"] != "rgb(255, 255, 255)", backgrounds
    assert backgrounds["containerBg"] != "rgb(255, 255, 255)", backgrounds
    _assert_clean_workspace_url(page)


def test_relative_site_assets_navigation_and_history(
    e2e_session: tuple[Page, BrowserE2EHarness, _ErrorRecorder],
) -> None:
    page, harness, _ = e2e_session
    site = harness.workspace / "site"
    (site / "chapters").mkdir(parents=True)
    _ = (site / "index.html").write_text("""
        <!doctype html>
        <link rel="stylesheet" href="./style.css">
        <script type="module" src="./main.mjs"></script>
        <p>Loading</p><a href="./chapters/one.htm#part"><span>Chapter</span></a>
        <a href="../notes.md#heading">Notes</a><a href="./chapters/">Folder</a>
    """)
    _ = (site / "style.css").write_text("p { color: rgb(11, 22, 33) }")
    _ = (site / "main.mjs").write_text("""
        const data = await (await fetch("./data.json")).json();
        document.querySelector("p").textContent = data.title;
    """)
    _ = (site / "data.json").write_text('{"title":"Ready"}')
    _ = (site / "chapters" / "one.htm").write_text("""
        <!doctype html><a href="#part">Jump</a><div style="height:150vh"></div>
        <section id="part"><a href="../index.html">Home</a></section>
    """)
    _ = (harness.workspace / "notes.md").write_text("# Heading")
    _open_idle_agent(page, harness.origin)
    _open_workspace_file(page, "site", "index.html")
    frame = page.frame_locator('[data-testid="workspace-html"]')
    expect(frame.locator("p")).to_have_text("Ready")
    expect(frame.locator("p")).to_have_css("color", "rgb(11, 22, 33)")
    frame.get_by_text("Chapter").click()
    expect(page.get_by_test_id("path-leaf")).to_have_text("one.htm")
    expect(page.get_by_role("tab", name="one.htm")).to_have_attribute("aria-selected", "true")
    expect(frame.locator("#part")).to_be_in_viewport()
    frame.get_by_text("Home").click()
    expect(page.get_by_test_id("path-leaf")).to_have_text("index.html")
    _ = page.go_back()
    expect(page.get_by_test_id("path-leaf")).to_have_text("one.htm")
    _ = page.go_forward()
    expect(page.get_by_test_id("path-leaf")).to_have_text("index.html")
    frame.get_by_text("Notes").click()
    expect(page.get_by_role("heading", name="Heading")).to_be_visible()
    _ = page.go_back()
    frame.get_by_text("Folder").click()
    expect(page.get_by_role("tab", name="chapters")).to_have_attribute("aria-selected", "true")
    _assert_clean_workspace_url(page)
