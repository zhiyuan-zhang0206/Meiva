from __future__ import annotations

import re

import pytest
from playwright.sync_api import Browser, Locator, Page, expect

from tests.e2e._ports import FRONTEND_URL
from tests.e2e.visual.stubbed_home import OVERRIDE_BASE_URL
from tests.e2e.visual.v2_clock_harness import (
    I3Scenario,
    V2BackendState,
    drain_clock_trace,
    emit_sse,
    load_i3_scenario,
    open_v2_page,
)

WORKING_ROW = '[data-testid="pending-live-activity-window"]'
TURN_TITLE = '[data-testid="turn-toggle"]'
WORKING_TEXT = re.compile(r"^Working for (?=\d)(?:(\d+)m)? ?(?:(\d+)s)?$")
WORKED_TEXT = re.compile(r"^Worked for (?=\d)(?:(\d+)m)? ?(?:(\d+)s)?$")


@pytest.fixture(scope="session")
def frontend_target(request: pytest.FixtureRequest) -> str:
    if OVERRIDE_BASE_URL:
        return OVERRIDE_BASE_URL
    request.getfixturevalue("frontend_proc")
    return FRONTEND_URL


def _parse_seconds(text: str, pattern: re.Pattern[str]) -> int:
    match = pattern.match(text.strip())
    assert match, f"unexpected clock label {text!r} (expected {pattern.pattern})"
    return int(match.group(1) or 0) * 60 + int(match.group(2) or 0)


def _read_working(locator: Locator) -> int:
    expect(locator).to_have_text(WORKING_TEXT, timeout=5_000)
    return _parse_seconds(locator.inner_text(), WORKING_TEXT)


def _sidebar_agent(page: Page, agent_id: int) -> Locator:
    return page.locator("li.agent-row-item").get_by_role(
        "button", name=re.compile(rf"^#{agent_id}\b")
    )


def _assert_clock_trace(
    trace: list[dict[str, str]],
    *,
    group_by: dict[str, str] | None = None,
) -> None:
    assert trace, "expected MutationObserver to record at least one Working/Worked header"
    max_by_group: dict[str, int] = {}
    for entry in trace:
        text = entry["text"].strip()
        assert text not in {"Working", "Worked"}, f"saw un-numbered clock header: {entry!r}"
        if WORKING_TEXT.match(text):
            seconds = _parse_seconds(text, WORKING_TEXT)
        elif WORKED_TEXT.match(text):
            seconds = _parse_seconds(text, WORKED_TEXT)
        else:
            continue
        assert seconds >= 1, f"saw zero-second header: {entry!r}"
        key = entry["key"]
        group = group_by.get(key, key) if group_by else "default"
        prev = max_by_group.get(group)
        if prev is not None:
            assert seconds >= prev, (
                f"clock regressed in group {group!r}: {prev}s -> {seconds}s ({entry!r})"
            )
        max_by_group[group] = seconds


def _assert_monotonic_across_reload_switch_reconnect(
    page: Page, baseline: int, trace: list[dict[str, str]], scenario: I3Scenario
) -> int:
    drain_clock_trace(page, trace)
    _ = page.reload(wait_until="domcontentloaded")
    _ = page.wait_for_function(
        "() => window.__meivaV2Sse && window.__meivaV2Sse.ready()", timeout=15_000
    )
    title = page.locator(TURN_TITLE).last
    after_reload = _read_working(title)
    assert after_reload >= baseline, f"regressed across reload: {baseline}s -> {after_reload}s"

    _sidebar_agent(page, scenario.other_agent_id).click()
    expect(page.locator(TURN_TITLE)).to_have_count(0, timeout=5_000)
    _sidebar_agent(page, scenario.agent_id).click()
    after_switch = _read_working(title)
    assert after_switch >= after_reload, (
        f"regressed across switch: {after_reload}s -> {after_switch}s"
    )

    prev_opens = int(str(page.evaluate("() => window.__meivaV2Sse.openCount()")))
    assert int(str(page.evaluate("() => window.__meivaV2Sse.disconnect()"))) >= 1
    _ = page.wait_for_function(
        "prev => window.__meivaV2Sse.openCount() > prev && window.__meivaV2Sse.ready()",
        arg=prev_opens,
        timeout=15_000,
    )
    after_reconnect = _read_working(title)
    assert after_reconnect >= after_switch, (
        f"regressed across SSE reconnect: {after_switch}s -> {after_reconnect}s"
    )
    return after_reconnect


def test_i3_clock_survives_reload_switch_reconnect_and_block_completion(
    playwright_browser: Browser,
    frontend_target: str,
) -> None:
    scenario = load_i3_scenario()
    state = V2BackendState(scenario)
    page = open_v2_page(playwright_browser, frontend_target, state)
    trace: list[dict[str, str]] = []
    try:
        pending = page.locator(WORKING_ROW)
        assert _read_working(pending) == 1
        scenario.set_browser_clock(page, state.stage, seconds=1)
        expect(pending).to_have_text("Working for 2s", timeout=5_000)

        state.stage = "mid_reasoning"
        scenario.set_browser_clock(page, state.stage)
        reasoning = scenario.block_frames("blk-reason-1")
        snapshot_seq = scenario.draft_sequence(state.stage, "blk-reason-1")
        assert emit_sse(page, "all", reasoning[:snapshot_seq]) >= 1
        title = page.locator(TURN_TITLE).first
        expect(title).to_have_text("Working for 3s", timeout=5_000)
        after_reconnect = _assert_monotonic_across_reload_switch_reconnect(page, 3, trace, scenario)
        assert after_reconnect == 3

        state.stage = "after_tool_result"
        scenario.set_browser_clock(page, state.stage)
        assert (
            emit_sse(
                page,
                "all",
                [
                    *reasoning[snapshot_seq:],
                    *scenario.block_frames("blk-tool-1"),
                    *scenario.block_frames("blk-tool-result-1"),
                ],
            )
            >= 1
        )
        expect(title).to_have_text("Working for 8s", timeout=5_000)

        state.stage = "after_visible_reply_empty_next_block"
        assert emit_sse(page, "all", scenario.head(state.stage)) >= 1
        expect(title).to_have_text("Worked for 8s", timeout=5_000)
        drain_clock_trace(page, trace)
        _assert_clock_trace(trace)
        scenario.assert_boundary_rows_hidden(page, state.stage)
    finally:
        page.context.close()


def test_i3_work_after_visible_reply_counts_from_previous_end_and_settles(
    playwright_browser: Browser,
    frontend_target: str,
) -> None:
    scenario = load_i3_scenario()
    state = V2BackendState(scenario, stage="after_visible_reply_empty_next_block")
    page = open_v2_page(playwright_browser, frontend_target, state)
    trace: list[dict[str, str]] = []
    continued_header_ids: list[str] = []
    try:
        first = page.locator(TURN_TITLE).first
        second = page.locator(TURN_TITLE).nth(1)
        expect(first).to_have_text("Worked for 8s", timeout=5_000)
        expect(
            page.get_by_text("Initial health check passed; running verification next.")
        ).to_be_visible()
        drain_clock_trace(page, trace)
        _assert_clock_trace(trace)
        trace.clear()

        state.stage = "continuing_after_visible_reply"
        scenario.set_browser_clock(page, state.stage)
        reasoning = scenario.block_frames("blk-reason-2")
        snapshot_seq = scenario.draft_sequence(state.stage, "blk-reason-2")
        assert emit_sse(page, "all", reasoning[:snapshot_seq]) >= 1
        expect(second).to_have_text("Working for 2s", timeout=5_000)
        live_id = second.locator("xpath=ancestor::*[@data-turn-id][1]").get_attribute(
            "data-turn-id"
        )
        assert live_id is not None
        continued_header_ids.append(live_id)
        drain_clock_trace(page, trace)
        _ = page.reload(wait_until="domcontentloaded")
        expect(second).to_have_text("Working for 2s", timeout=5_000)

        scenario.set_browser_clock(page, state.stage, seconds=1)
        expect(second).to_have_text("Working for 3s", timeout=5_000)
        state.stage = "mid_turn_steered_input"
        reply = scenario.block_frames("blk-reply-2")
        reply_snapshot_seq = scenario.draft_sequence(state.stage, "blk-reply-2")
        assert emit_sse(page, "all", [*reasoning[snapshot_seq:], scenario.head(state.stage)]) >= 1
        expect(page.get_by_text("Also include disk usage summary")).to_be_visible()
        expect(second).to_have_text("Worked for 3s", timeout=5_000)

        state.stage = "turn_ended_settled"
        assert emit_sse(page, "all", [*reply[reply_snapshot_seq:], scenario.head(state.stage)]) >= 1
        expect(page.get_by_text("Verification complete and disk usage is nominal.")).to_be_visible()
        scenario.set_browser_clock(page, state.stage)
        state.status = "idling"
        assert emit_sse(page, "global", scenario.agent_updated) >= 1
        expect(second).to_have_text("Worked for 3s", timeout=5_000)

        drain_clock_trace(page, trace)
        settled_id = second.locator("xpath=ancestor::*[@data-turn-id][1]").get_attribute(
            "data-turn-id"
        )
        assert settled_id is not None
        scenario.assert_boundary_rows_hidden(page, state.stage)
        continued_header_ids.append(settled_id)
        _assert_clock_trace(
            trace, group_by=dict.fromkeys(continued_header_ids, "after-visible-reply")
        )
    finally:
        page.context.close()


def test_idle_agent_freezes_clock_even_with_an_open_turn_snapshot(
    playwright_browser: Browser,
    frontend_target: str,
) -> None:
    scenario = load_i3_scenario()
    state = V2BackendState(scenario, stage="after_tool_result")
    page = open_v2_page(playwright_browser, frontend_target, state)
    try:
        title = page.locator(TURN_TITLE).first
        expect(title).to_have_text("Working for 8s", timeout=5_000)
        state.status = "idling"
        assert emit_sse(page, "global", scenario.agent_updated) >= 1
        expect(title).to_have_text("Worked for 8s", timeout=5_000)
        scenario.set_browser_clock(page, state.stage, seconds=4)
        page.wait_for_timeout(1_200)
        expect(title).to_have_text("Worked for 8s")
    finally:
        page.context.close()


def test_delta_seq_gap_refetches_generated_snapshot_without_blanking_draft(
    playwright_browser: Browser,
    frontend_target: str,
) -> None:
    scenario = load_i3_scenario()
    state = V2BackendState(scenario, stage="mid_reasoning")
    page = open_v2_page(playwright_browser, frontend_target, state)
    try:
        page.locator(TURN_TITLE).first.click()
        page.get_by_role("button", name=re.compile(r"^Thinking for")).click()
        draft_text = page.get_by_text(re.compile(r"^Checking service"))
        expect(draft_text).to_be_visible(timeout=5_000)
        before_refetches = len(state.after_seq_requests)
        _ = page.evaluate(
            """() => {
              const workingText = 'Checking service';
              let disappeared = false;
              const check = () => {
                if (!document.body.textContent.includes(workingText)) disappeared = true;
              };
              const obs = new MutationObserver(check);
              obs.observe(document.body, { subtree: true, childList: true, characterData: true });
              window.__stopBlankObs = () => { obs.disconnect(); return disappeared; };
            }"""
        )

        state.stage = "after_tool_result"
        final_frame = scenario.block_frames("blk-reason-1")[-1]
        assert emit_sse(page, "all", final_frame) >= 1
        expect(page.get_by_text("Checking service health first.")).to_be_visible(timeout=5_000)
        assert page.evaluate("() => window.__stopBlankObs()") is False
        assert len(state.after_seq_requests) > before_refetches
    finally:
        page.context.close()
