# meiva:note
# The chrome band under a primary message row, plus the absence of below-card
# timestamp/copy chrome inside a work block's children, measured in a real
# engine: a primary `.timeline-item` pads its bottom by 1rem (16px) and hands
# that height back with a negative margin, so its hover band sits inside every
# clipping ancestor (`overflow` other than visible, or `content-visibility`
# paint containment), whereas secondary work items inside `[data-turn-id]` omit
# below-card timestamps and copy buttons.
# meiva:link tests/e2e/visual/docs/layout-invariants.md

from __future__ import annotations

import pytest
from playwright.sync_api import Browser, expect

from tests.e2e._ports import FRONTEND_URL
from tests.e2e._timeline import fixture_item_key
from tests.e2e.visual.stubbed_home import (
    OVERRIDE_BASE_URL,
    new_context,
    open_page,
    work_block_items,
)

TOLERANCE_PX = 1
EXPANDED_SETTINGS: list[dict[str, object]] = [
    {"key": "display.show_timestamp_weekday", "value": True},
]


@pytest.fixture(scope="session")
def frontend_target(request: pytest.FixtureRequest) -> str:
    if OVERRIDE_BASE_URL:
        return OVERRIDE_BASE_URL
    request.getfixturevalue("frontend_proc")
    return FRONTEND_URL


# meiva:note
# Read the primary message row's stamp and every ancestor that clips it (`overflow`
# other than visible, or `content-visibility` paint containment), and verify that
# the expanded work block's child rows mount neither below-card timestamps nor
# copy controls.
# meiva:link tests/e2e/visual/docs/layout-invariants.md
MEASURE_JS = """
(humanId) => {
  const byMembers = (node) =>
    (node.getAttribute('data-turn-member-ids') || '').split(' ').filter(Boolean).length;
  const turns = [...document.querySelectorAll('[data-turn-id]')];
  const turn = turns.reduce((best, node) => (byMembers(node) > byMembers(best) ? node : best), turns[0]);
  if (!turn) return { error: 'no work block rendered' };
  const rows = [...turn.querySelectorAll('.timeline-item')];
  if (!rows.length) return { error: 'work block has no child row' };
  const turnChromeCount = turn.querySelectorAll('[data-testid="card-chrome"]').length;
  const humanRow = document.querySelector(`.timeline-item[data-item-id="${humanId}"]`);
  if (!humanRow) return { error: 'no primary human message row rendered' };
  const band = humanRow.querySelector('[data-testid="card-chrome"]');
  if (!band) return { error: 'primary human row mounted no chrome band' };
  const stamp = band.querySelector('span');
  if (!stamp) return { error: 'chrome band holds no timestamp' };
  const s = stamp.getBoundingClientRect();
  const clips = [];
  for (let node = stamp.parentElement; node; node = node.parentElement) {
    const style = getComputedStyle(node);
    const overflow = [style.overflow, style.overflowX, style.overflowY];
    const clipsByOverflow = overflow.some((value) => value !== 'visible');
    const clipsByContainment = style.contentVisibility !== 'visible';
    if (!clipsByOverflow && !clipsByContainment) continue;
    const r = node.getBoundingClientRect();
    clips.push({
      name: node.getAttribute('data-testid') || node.className || node.tagName,
      top: r.top,
      bottom: r.bottom,
      left: r.left,
      right: r.right,
      overflow: style.overflow,
    });
  }
  return {
    rowCount: rows.length,
    turnChromeCount,
    stamp: { top: s.top, bottom: s.bottom, left: s.left, right: s.right },
    clips,
    copyLabels: [...turn.querySelectorAll('button[aria-label]')].map((b) =>
      b.getAttribute('aria-label'),
    ),
    humanCopyLabel: (() => {
      const btn = band.querySelector('button');
      return btn ? btn.getAttribute('aria-label') : null;
    })(),
  };
}
"""


# meiva:note
# The suite always stubs `/api/**` and the event stream, so a deployed bundle
# (`OVERRIDE_BASE_URL`) answers the same rows as the local build: these tests measure
# their own fixture, never the deployment's data.
# meiva:link tests/e2e/visual/docs/layout-invariants.md
def _open_work_block(browser: Browser, base_url: str, width: int = 1280):
    ctx = new_context(browser, width)
    page = open_page(
        ctx,
        base_url,
        "/",
        stub_api=True,
        timeline_items=work_block_items(),
        settings=EXPANDED_SETTINGS,
    )
    page.wait_for_selector("[data-turn-id]", timeout=15_000)
    page.wait_for_timeout(1500)
    page.evaluate(
        """() => {
          for (const btn of document.querySelectorAll('[data-testid="turn-toggle"][data-expanded="false"]')) {
            btn.click();
          }
        }"""
    )
    page.wait_for_timeout(200)
    page.evaluate(
        """() => {
          for (const btn of document.querySelectorAll('[data-testid="card-toggle"][data-expanded="false"]')) {
            btn.click();
          }
        }"""
    )
    page.wait_for_timeout(300)
    page.locator(f'.timeline-item[data-item-id="{fixture_item_key("1.1")}"]').evaluate(
        "(row) => row.scrollIntoView({ block: 'center' })"
    )
    page.wait_for_timeout(300)
    return ctx, page


def test_last_block_timestamp_is_not_clipped(
    playwright_browser: Browser, frontend_target: str
) -> None:
    ctx, page = _open_work_block(playwright_browser, frontend_target)
    try:
        measured = page.evaluate(MEASURE_JS, fixture_item_key("1.1"))
        assert "error" not in measured, measured
        assert measured["rowCount"] >= 4, measured
        assert measured["turnChromeCount"] == 0, measured
        stamp = measured["stamp"]
        clips = measured["clips"]
        assert clips, "the band must sit inside a clipping ancestor (row containment + viewport)"
        for clip in clips:
            assert clip["top"] <= stamp["top"] + TOLERANCE_PX, (clip, stamp)
            assert stamp["bottom"] <= clip["bottom"] + TOLERANCE_PX, (
                f"the primary message timestamp is clipped by {clip['name']}: "
                f"stamp bottom {stamp['bottom']:.2f} vs clip bottom {clip['bottom']:.2f}"
            )
    finally:
        ctx.close()


# meiva:note
# Thinking / tool call / tool output carry no copy control in the real DOM: the
# jsdom suite owns the per-kind table, and this asserts the same rule survives the
# real renderer — PythonCode's own control and the hover band alike.
# meiva:link ui/web/src/docs/frontend-components/timeline-view/card-chrome.md
def test_copy_belongs_to_message_text_only(
    playwright_browser: Browser, frontend_target: str
) -> None:
    ctx, page = _open_work_block(playwright_browser, frontend_target)
    try:
        measured = page.evaluate(MEASURE_JS, fixture_item_key("1.1"))
        assert "error" not in measured, measured
        labels = measured["copyLabels"]
        assert [label for label in labels if label and "copy" in label.lower()] == [], labels
        assert measured["humanCopyLabel"] == "Copy message", measured
    finally:
        ctx.close()


def test_human_message_hover_scope_is_bubble_only(
    playwright_browser: Browser, frontend_target: str
) -> None:
    # meiva:link ui/web/src/docs/frontend-components/timeline-view/card-chrome.md
    ctx, page = _open_work_block(playwright_browser, frontend_target)
    try:
        row = page.locator(f'.timeline-item[data-item-id="{fixture_item_key("1.1")}"]')
        bubble = row.locator('[data-testid="user-message-bubble"]')
        band = row.locator('[data-testid="card-chrome"]')
        copy_btn = band.locator('button[aria-label="Copy message"]')

        row_box = row.bounding_box()
        bubble_box = bubble.bounding_box()
        copy_box = copy_btn.bounding_box()
        assert row_box is not None and bubble_box is not None and copy_box is not None
        assert bubble_box["x"] - row_box["x"] > 40, (row_box, bubble_box)

        bubble_mid_y = bubble_box["y"] + bubble_box["height"] / 2
        left_empty_x = row_box["x"] + 12

        page.mouse.move(left_empty_x, bubble_mid_y)
        page.wait_for_timeout(220)
        expect(band).to_have_css("opacity", "0")
        expect(band).to_have_css("pointer-events", "none")

        page.mouse.move(
            copy_box["x"] + copy_box["width"] / 2, bubble_box["y"] + bubble_box["height"] + 8
        )
        page.wait_for_timeout(220)
        expect(band).to_have_css("opacity", "0")
        expect(band).to_have_css("pointer-events", "none")

        copy_mid_x = copy_box["x"] + copy_box["width"] / 2
        page.mouse.move(copy_mid_x, bubble_mid_y)
        expect(band).to_have_css("opacity", "1")
        expect(band).to_have_css("pointer-events", "auto")

        page.mouse.move(copy_mid_x, bubble_box["y"] + bubble_box["height"] + 1)
        page.mouse.move(copy_mid_x, copy_box["y"] + copy_box["height"] / 2)
        page.wait_for_timeout(220)
        expect(band).to_have_css("opacity", "1")
        expect(band).to_have_css("pointer-events", "auto")

        page.mouse.move(left_empty_x, bubble_mid_y)
        expect(band).to_have_css("opacity", "0")
        expect(band).to_have_css("pointer-events", "none")

        turn = page.locator("[data-turn-id]").first
        turn_header = turn.locator("[data-turn-header]")
        turn_toggle = turn.locator('[data-testid="turn-toggle"]')
        turn_header.scroll_into_view_if_needed()
        turn_header_box = turn_header.bounding_box()
        turn_toggle_box = turn_toggle.bounding_box()
        assert turn_header_box is not None and turn_toggle_box is not None
        assert turn_toggle_box["width"] < turn_header_box["width"] - 40, (
            turn_toggle_box,
            turn_header_box,
        )
        page.mouse.click(
            turn_header_box["x"] + turn_header_box["width"] - 10,
            turn_toggle_box["y"] + turn_toggle_box["height"] / 2,
        )
        expect(turn_toggle).to_have_attribute("aria-expanded", "true")
        turn_toggle.click()
        expect(turn_toggle).to_have_attribute("aria-expanded", "false")
    finally:
        ctx.close()


def test_work_block_agent_message_matches_primary_hover_chrome(
    playwright_browser: Browser, frontend_target: str
) -> None:
    # meiva:link ui/web/src/docs/frontend-components/timeline-view/card-chrome.md
    items = [
        {
            "item_id": "1.0",
            "kind": "agent_reasoning",
            "payload": "checking status",
            "show_timestamp": True,
            "source": None,
            "created_at": "2026-08-07T00:00:00Z",
            "inbound_id": None,
        },
        {
            "item_id": "1.1",
            "kind": "agent_chat",
            "payload": "Internal work-block agent message body.",
            "user_facing": False,
            "show_timestamp": True,
            "source": None,
            "created_at": "2026-08-07T00:01:00Z",
            "inbound_id": None,
        },
        {
            "item_id": "1.2",
            "kind": "inbound_chat",
            "payload": "Peer agent message body.",
            "show_timestamp": True,
            "source": "agent:42",
            "created_at": "2026-08-07T00:02:00Z",
            "inbound_id": 2,
        },
        {
            "item_id": "2.0",
            "kind": "agent_chat",
            "payload": "Primary timeline agent reply.",
            "user_facing": True,
            "show_timestamp": True,
            "source": None,
            "created_at": "2026-08-07T00:03:00Z",
            "inbound_id": None,
        },
    ]
    ctx = new_context(playwright_browser, 1280)
    try:
        page = open_page(
            ctx,
            frontend_target,
            "/",
            stub_api=True,
            timeline_items=items,
            settings=EXPANDED_SETTINGS,
        )
        page.wait_for_selector("[data-turn-id]", timeout=15_000)
        page.locator('[data-testid="turn-toggle"]').click()
        peer_row = page.locator(f'.timeline-item[data-item-id="{fixture_item_key("1.2")}"]')
        peer_row.locator('[data-testid="card-toggle"]').click()

        primary_band = page.locator(
            f'.timeline-item[data-item-id="{fixture_item_key("2.0")}"] [data-testid="card-chrome"]'
        )
        primary_style = primary_band.evaluate(
            """el => {
              const s = getComputedStyle(el);
              return { borderTopWidth: s.borderTopWidth, bg: s.backgroundColor, height: el.getBoundingClientRect().height };
            }"""
        )

        for item_id in ("1.1", "1.2"):
            page.evaluate(
                "() => { if (document.activeElement instanceof HTMLElement) document.activeElement.blur(); }"
            )
            page.mouse.move(0, 0)
            row = page.locator(f'.timeline-item[data-item-id="{fixture_item_key(item_id)}"]')
            body = row.locator("[data-quote-body] > *").first
            band = row.locator('[data-testid="card-chrome"]')
            stamp = band.locator("span")
            copy_btn = band.locator('button[aria-label="Copy message"]')

            expect(band).to_have_css("opacity", "0")
            expect(band).to_have_css("pointer-events", "none")
            assert stamp.inner_text().strip() != ""
            assert copy_btn.count() == 1
            assert band.evaluate("el => el.closest('[data-quote-body]') === null")

            band_style = band.evaluate(
                """el => {
                  const s = getComputedStyle(el);
                  return { borderTopWidth: s.borderTopWidth, bg: s.backgroundColor, height: el.getBoundingClientRect().height };
                }"""
            )
            assert band_style["borderTopWidth"] == primary_style["borderTopWidth"] == "0px"
            assert band_style["bg"] == primary_style["bg"]
            assert abs(band_style["height"] - primary_style["height"]) <= TOLERANCE_PX

            body_box = body.bounding_box()
            stamp_box = stamp.bounding_box()
            assert body_box is not None and stamp_box is not None
            assert body_box["y"] + body_box["height"] <= stamp_box["y"] + TOLERANCE_PX

            row.hover()
            expect(band).to_have_css("opacity", "1")
            expect(band).to_have_css("pointer-events", "auto")

            clips = stamp.evaluate(
                """el => {
                  const s = el.getBoundingClientRect();
                  const out = [];
                  for (let n = el.parentElement; n; n = n.parentElement) {
                    const st = getComputedStyle(n);
                    if ([st.overflow, st.overflowX, st.overflowY].some(v => v !== 'visible') || st.contentVisibility !== 'visible') {
                      const r = n.getBoundingClientRect();
                      out.push({ top: r.top, bottom: r.bottom, stampTop: s.top, stampBottom: s.bottom });
                    }
                  }
                  return out;
                }"""
            )
            assert clips
            for clip in clips:
                assert clip["top"] <= clip["stampTop"] + TOLERANCE_PX, clip
                assert clip["stampBottom"] <= clip["bottom"] + TOLERANCE_PX, clip
    finally:
        ctx.close()
