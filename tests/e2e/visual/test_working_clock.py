from __future__ import annotations

import re
from datetime import timedelta

import pytest
from playwright.sync_api import Browser, Locator, Page, expect

from tests.e2e._ports import FRONTEND_URL
from tests.e2e.visual.stubbed_home import OVERRIDE_BASE_URL
from tests.e2e.visual.v2_clock_harness import (
    V2BackendState,
    drain_clock_trace,
    emit_sse,
    fmt_iso,
    open_v2_page,
    server_now,
)

WORKING_ROW = '[data-testid="pending-live-activity-window"]'
TURN_TITLE = '[data-testid="turn-toggle"]'
WORKING_TEXT = re.compile(r"^Working for (?=\d)(?:(\d+)m)? ?(?:(\d+)s)?$")
WORKED_TEXT = re.compile(r"^Worked for (?=\d)(?:(\d+)m)? ?(?:(\d+)s)?$")
TICK_WAIT_MS = 2_300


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
    page: Page, baseline: int, trace: list[dict[str, str]]
) -> int:
    drain_clock_trace(page, trace)
    page.reload(wait_until="domcontentloaded")
    page.wait_for_function(
        "() => window.__meivaV2Sse && window.__meivaV2Sse.ready()", timeout=15_000
    )
    title = page.locator(TURN_TITLE).last
    after_reload = _read_working(title)
    assert after_reload >= baseline, f"regressed across reload: {baseline}s -> {after_reload}s"

    _sidebar_agent(page, 2).click()
    expect(page.get_by_text("Agent 2 standing by")).to_be_visible(timeout=5_000)
    _sidebar_agent(page, 1).click()
    after_switch = _read_working(title)
    assert after_switch >= after_reload, (
        f"regressed across switch: {after_reload}s -> {after_switch}s"
    )

    prev_opens: int = page.evaluate("() => window.__meivaV2Sse.openCount()")
    assert page.evaluate("() => window.__meivaV2Sse.disconnect()") >= 1
    page.wait_for_function(
        "prev => window.__meivaV2Sse.openCount() > prev && window.__meivaV2Sse.ready()",
        arg=prev_opens,
        timeout=15_000,
    )
    after_reconnect = _read_working(title)
    assert after_reconnect >= after_switch, (
        f"regressed across SSE reconnect: {after_switch}s -> {after_reconnect}s"
    )
    return after_reconnect


def test_i3_working_and_worked_clock_never_regress_or_reset_on_v2_frames(
    playwright_browser: Browser,
    frontend_target: str,
) -> None:
    turn_start = fmt_iso(server_now(-12.0))
    state = V2BackendState(
        agent1_status="running",
        active_turn_id="turn-1",
        active_turn_started_at=turn_start,
        items=[
            V2BackendState.event(
                agent_id=1,
                seq=1,
                kind="input",
                started_at=turn_start,
                ended_at=turn_start,
                body={
                    "type": "input",
                    "text": "Run invariant I3",
                    "source": "user",
                    "inbound_id": 1,
                },
            )
        ],
        agent2_items=[
            V2BackendState.event(
                agent_id=2,
                seq=1,
                kind="reply",
                started_at=turn_start,
                ended_at=turn_start,
                turn_id=None,
                body={"type": "reply", "text": "Agent 2 standing by", "user_facing": True},
            )
        ],
    )
    page = open_v2_page(playwright_browser, frontend_target, state)
    trace: list[dict[str, str]] = []
    try:
        pending = page.locator(WORKING_ROW)
        pending_t0 = _read_working(pending)
        assert pending_t0 >= 10, f"expected >=10s from skewed server clock, got {pending_t0}s"
        page.wait_for_timeout(TICK_WAIT_MS)
        pending_t1 = _read_working(pending)
        assert pending_t1 >= pending_t0 + 1, (
            f"pending clock stalled: {pending_t0}s -> {pending_t1}s"
        )

        state.active_drafts = [
            V2BackendState.draft_block(
                block_id="blk-reason-1",
                kind="reasoning",
                text="Analyzing the invariant...",
                delta_seq="1",
                started_at=turn_start,
            )
        ]
        assert (
            emit_sse(
                page,
                "all",
                V2BackendState.draft_event(
                    block_id="blk-reason-1",
                    kind="reasoning",
                    delta_seq="1",
                    op="replace",
                    text="Analyzing the invariant...",
                    started_at=turn_start,
                ),
            )
            >= 1
        )
        title = page.locator(TURN_TITLE).last
        after_draft = _read_working(title)
        assert after_draft >= pending_t1, (
            f"regressed on first draft: {pending_t1}s -> {after_draft}s"
        )

        after_reconnect = _assert_monotonic_across_reload_switch_reconnect(page, after_draft, trace)

        block1_end = fmt_iso(server_now())
        state.items.append(
            V2BackendState.event(
                agent_id=1,
                seq=2,
                kind="reasoning",
                started_at=turn_start,
                ended_at=block1_end,
                block_id="blk-reason-1",
                body={"type": "reasoning", "text": "Analyzing the invariant..."},
            )
        )
        state.active_drafts = [
            V2BackendState.draft_block(
                block_id="blk-code-2",
                kind="tool_call",
                text="print('ok')",
                delta_seq="1",
                started_at=block1_end,
            )
        ]
        emit_sse(
            page,
            "all",
            [
                V2BackendState.draft_event(
                    block_id="blk-reason-1",
                    kind="reasoning",
                    delta_seq="2",
                    op="append",
                    text="",
                    started_at=turn_start,
                    ended_at=block1_end,
                    done=True,
                ),
                {"role": "timeline_head", "agent_id": 1, "head_seq": "2", "freshness": "fresh"},
            ],
        )
        page.wait_for_timeout(400)
        after_block_end = _read_working(title)
        assert after_block_end >= after_reconnect, (
            f"regressed when block completed: {after_reconnect}s -> {after_block_end}s"
        )

        turn_end = fmt_iso(server_now(1.0))
        state.items.append(
            V2BackendState.event(
                agent_id=1,
                seq=3,
                kind="tool_call",
                started_at=block1_end,
                ended_at=turn_end,
                block_id="blk-code-2",
                body={"type": "tool_call", "text": "print('ok')", "tool": "python"},
            )
        )
        state.active_turn_id = None
        state.active_turn_started_at = None
        state.active_drafts = []
        state.agent1_status = "idling"
        emit_sse(
            page,
            "all",
            {"role": "timeline_head", "agent_id": 1, "head_seq": "3", "freshness": "fresh"},
        )
        emit_sse(page, "global", {"role": "agent_updated", "agent_id": 1})
        expect(title).to_have_text(WORKED_TEXT, timeout=5_000)
        worked_seconds = _parse_seconds(title.inner_text(), WORKED_TEXT)
        assert worked_seconds >= after_block_end, (
            f"Worked for regressed below last Working for: {after_block_end}s -> {worked_seconds}s"
        )
        drain_clock_trace(page, trace)
        _assert_clock_trace(trace)
    finally:
        page.context.close()


def test_i3_continue_working_after_mid_turn_visible_reply_never_jumps(
    playwright_browser: Browser,
    frontend_target: str,
) -> None:
    t0_dt = server_now(-300.0)
    t0 = fmt_iso(t0_dt)
    t1 = fmt_iso(t0_dt + timedelta(seconds=15))
    reply_end = fmt_iso(server_now(-3.0))
    state = V2BackendState(
        agent1_status="running",
        active_turn_id="turn-1",
        active_turn_started_at=t0,
        items=[
            V2BackendState.event(
                agent_id=1,
                seq=1,
                kind="input",
                started_at=t0,
                ended_at=t0,
                body={
                    "type": "input",
                    "text": "Send update then keep working",
                    "source": "user",
                    "inbound_id": 1,
                },
            ),
            V2BackendState.event(
                agent_id=1,
                seq=2,
                kind="reasoning",
                started_at=t0,
                ended_at=t1,
                block_id="blk-1",
                body={"type": "reasoning", "text": "Initial analysis"},
            ),
            V2BackendState.event(
                agent_id=1,
                seq=3,
                kind="reply",
                started_at=t1,
                ended_at=reply_end,
                block_id="blk-reply",
                body={"type": "reply", "text": "Interim progress update", "user_facing": True},
            ),
        ],
    )
    page = open_v2_page(playwright_browser, frontend_target, state)
    trace: list[dict[str, str]] = []
    try:
        first_toggle = page.locator(TURN_TITLE).first
        expect(first_toggle).to_have_text("Worked for 15s", timeout=5_000)

        state.active_drafts = [
            V2BackendState.draft_block(
                block_id="blk-after-reply",
                kind="reasoning",
                text="Continuing after visible reply...",
                delta_seq="1",
                started_at=reply_end,
            )
        ]
        assert (
            emit_sse(
                page,
                "all",
                V2BackendState.draft_event(
                    block_id="blk-after-reply",
                    kind="reasoning",
                    delta_seq="1",
                    op="replace",
                    text="Continuing after visible reply...",
                    started_at=reply_end,
                ),
            )
            >= 1
        )
        second_toggle = page.locator(TURN_TITLE).nth(1)
        block2_t0 = _read_working(second_toggle)
        assert block2_t0 < 30, f"post-reply block jumped to turn start: {block2_t0}s"
        page.wait_for_timeout(TICK_WAIT_MS)
        block2_t1 = _read_working(second_toggle)
        assert block2_t1 >= block2_t0 + 1

        drain_clock_trace(page, trace)
        page.reload(wait_until="domcontentloaded")
        page.wait_for_function(
            "() => window.__meivaV2Sse && window.__meivaV2Sse.ready()", timeout=15_000
        )
        second_toggle = page.locator(TURN_TITLE).nth(1)
        block2_after_reload = _read_working(second_toggle)
        assert block2_after_reload >= block2_t1

        block2_end = fmt_iso(server_now(1.0))
        state.items.append(
            V2BackendState.event(
                agent_id=1,
                seq=4,
                kind="reasoning",
                started_at=reply_end,
                ended_at=block2_end,
                block_id="blk-after-reply",
                body={"type": "reasoning", "text": "Continuing after visible reply..."},
            )
        )
        state.active_turn_id = None
        state.active_turn_started_at = None
        state.active_drafts = []
        state.agent1_status = "idling"
        emit_sse(
            page,
            "all",
            {"role": "timeline_head", "agent_id": 1, "head_seq": "4", "freshness": "fresh"},
        )
        emit_sse(page, "global", {"role": "agent_updated", "agent_id": 1})
        expect(second_toggle).to_have_text(WORKED_TEXT, timeout=5_000)
        worked2 = _parse_seconds(second_toggle.inner_text(), WORKED_TEXT)
        assert worked2 >= block2_after_reload
        assert worked2 < 60
        drain_clock_trace(page, trace)
        _assert_clock_trace(
            trace,
            group_by={
                "sk-1-2": "block1",
                "runtime.draft.1.turn-1.reasoning.blk-after-reply": "block2",
                "sk-1-4": "block2",
            },
        )
    finally:
        page.context.close()


def test_i3_idle_agent_stops_working_and_ticking_even_when_store_has_unclosed_turn(
    playwright_browser: Browser,
    frontend_target: str,
) -> None:
    t0_dt = server_now(-15.0)
    t0 = fmt_iso(t0_dt)
    t1 = fmt_iso(t0_dt + timedelta(seconds=6))
    state = V2BackendState(
        agent1_status="running",
        active_turn_id="turn-open",
        active_turn_started_at=t0,
        items=[
            V2BackendState.event(
                agent_id=1,
                seq=1,
                kind="input",
                started_at=t0,
                ended_at=t0,
                turn_id="turn-open",
                body={
                    "type": "input",
                    "text": "Check idle gate",
                    "source": "user",
                    "inbound_id": 1,
                },
            ),
            V2BackendState.event(
                agent_id=1,
                seq=2,
                kind="reasoning",
                started_at=t0,
                ended_at=t1,
                turn_id="turn-open",
                body={"type": "reasoning", "text": "Finished thinking"},
            ),
        ],
    )
    page = open_v2_page(playwright_browser, frontend_target, state)
    trace: list[dict[str, str]] = []
    try:
        title = page.locator(TURN_TITLE).last
        running_s = _read_working(title)
        assert running_s >= 13

        state.agent1_status = "idling"
        assert emit_sse(page, "global", {"role": "agent_updated", "agent_id": 1}) >= 1
        expect(title).to_have_text(WORKED_TEXT, timeout=5_000)
        settled_label = title.inner_text().strip()
        assert settled_label == "Worked for 6s"
        page.wait_for_timeout(TICK_WAIT_MS)
        assert title.inner_text().strip() == settled_label, (
            "clock kept ticking after agent went idling"
        )
        drain_clock_trace(page, trace)
        assert trace and all(e["text"].strip() not in {"Working", "Worked"} for e in trace)
    finally:
        page.context.close()


def test_delta_seq_gap_refetches_immediately_without_blanking_draft(
    playwright_browser: Browser,
    frontend_target: str,
) -> None:
    t0 = fmt_iso(server_now(-5.0))
    state = V2BackendState(
        agent1_status="running",
        active_turn_id="turn-1",
        active_turn_started_at=t0,
        delivery_mode="naive",
        items=[
            V2BackendState.event(
                agent_id=1,
                seq=1,
                kind="input",
                started_at=t0,
                ended_at=t0,
                body={
                    "type": "input",
                    "text": "Stream with gap",
                    "source": "user",
                    "inbound_id": 1,
                },
            )
        ],
        active_drafts=[
            V2BackendState.draft_block(
                block_id="blk-reply-gap",
                kind="reply",
                text="Visible before gap",
                delta_seq="1",
                started_at=t0,
            )
        ],
    )
    page = open_v2_page(playwright_browser, frontend_target, state)
    try:
        expect(page.get_by_text("Visible before gap")).to_be_visible(timeout=5_000)
        before_refetches = len(state.after_seq_requests)

        state.active_drafts = [
            V2BackendState.draft_block(
                block_id="blk-reply-gap",
                kind="reply",
                text="Visible before gap and recovered cleanly",
                delta_seq="3",
                started_at=t0,
            )
        ]
        page.evaluate(
            """() => {
              window.__sawBlankDraft = false;
              const check = () => {
                const prose = document.querySelector('[data-testid="agent-message-prose"]');
                if (!prose || prose.textContent.trim().length === 0) window.__sawBlankDraft = true;
              };
              const obs = new MutationObserver(check);
              obs.observe(document.body, { subtree: true, childList: true, characterData: true });
              window.__stopBlankObs = () => { obs.disconnect(); return window.__sawBlankDraft; };
            }"""
        )
        assert (
            emit_sse(
                page,
                "all",
                V2BackendState.draft_event(
                    block_id="blk-reply-gap",
                    kind="reply",
                    delta_seq="3",
                    op="append",
                    text=" skipped-frame",
                    started_at=t0,
                ),
            )
            >= 1
        )
        expect(page.get_by_text("Visible before gap and recovered cleanly")).to_be_visible(
            timeout=5_000
        )
        saw_blank: bool = page.evaluate("() => window.__stopBlankObs()")
        assert not saw_blank, "draft text blanked out on delta_seq gap"
        assert len(state.after_seq_requests) > before_refetches, (
            "client did not immediately refetch /timeline/v2?after_seq= on delta_seq gap"
        )
    finally:
        page.context.close()
