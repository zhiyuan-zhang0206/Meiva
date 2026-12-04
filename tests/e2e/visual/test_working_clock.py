from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import Browser, Locator, Page, Route, expect

from base.api_contracts.agent_contract import harness_capabilities
from tests.e2e._ports import FRONTEND_URL
from tests.e2e.visual.stubbed_home import OVERRIDE_BASE_URL, new_context

WORKING_ROW = '[data-testid="pending-live-activity-window"]'
TURN_TITLE = '[data-testid="turn-toggle"]'
WORKING_TEXT = re.compile(r"^Working for (?=\d)(?:(\d+)m)? ?(?:(\d+)s)?$")
WORKED_TEXT = re.compile(r"^Worked for (?=\d)(?:(\d+)m)? ?(?:(\d+)s)?$")
TICK_WAIT_MS = 2_300

SERVER_CLOCK_SKEW_SECONDS = 180.0

_SCRIPTED_V2_SSE_JS = """
(() => {
  const CLOSED = 2;
  const streams = [];
  let v2OpenCount = 0;
  const isV2All = (s) => s.url.includes("/api/stream") && s.url.includes("timeline=2");
  const isGlobal = (s) =>
    (s.url.includes("/api/stream") && s.url.includes("global")) ||
    (s.url.includes("/api/system") && !s.url.includes("/api/system/all"));
  class ScriptedV2EventSource {
    static CONNECTING = 0; static OPEN = 1; static CLOSED = 2;
    constructor(url) {
      this.url = url;
      this.readyState = ScriptedV2EventSource.CONNECTING;
      this.onopen = null;
      this.onmessage = null;
      this.onerror = null;
      this._listeners = {};
      streams.push(this);
      setTimeout(() => {
        if (this.readyState === CLOSED) return;
        this.readyState = ScriptedV2EventSource.OPEN;
        if (isV2All(this)) v2OpenCount += 1;
        if (this.onopen) this.onopen({});
        for (const h of this._listeners["open"] || []) h({});
      }, 15);
    }
    addEventListener(type, handler) {
      (this._listeners[type] = this._listeners[type] || []).push(handler);
    }
    removeEventListener(type, handler) {
      const list = this._listeners[type];
      if (list) this._listeners[type] = list.filter((h) => h !== handler);
    }
    close() { this.readyState = CLOSED; }
  }
  const deliver = (stream, payload) => {
    const message = { data: JSON.stringify(payload) };
    let delivered = 0;
    if (stream.onmessage) { stream.onmessage(message); delivered += 1; }
    for (const h of stream._listeners["message"] || []) { h(message); delivered += 1; }
    return delivered;
  };
  window.EventSource = ScriptedV2EventSource;
  window.__meivaV2Sse = {
    ready: () =>
      streams.some((s) => isV2All(s) && s.readyState === ScriptedV2EventSource.OPEN && !!s.onmessage),
    openCount: () => v2OpenCount,
    emit: (ch, events) => {
      const batch = Array.isArray(events) ? events : [events];
      let delivered = 0;
      const targets = ch === "global" ? streams.filter(isGlobal) : streams.filter(isV2All);
      for (const s of targets) {
        if (s.readyState !== ScriptedV2EventSource.OPEN) continue;
        if (s.url.includes("/api/stream")) {
          delivered += deliver(s, { ch, events: batch });
        } else {
          for (const ev of batch) delivered += deliver(s, ev);
        }
      }
      return delivered;
    },
    disconnect: () => {
      let closed = 0;
      for (const s of streams.filter(isV2All)) {
        if (s.readyState === CLOSED) continue;
        s.readyState = CLOSED;
        if (s.onerror) s.onerror({});
        for (const h of s._listeners["error"] || []) h({});
        closed += 1;
      }
      return closed;
    },
  };
})();
"""


@pytest.fixture(scope="session")
def frontend_target(request: pytest.FixtureRequest) -> str:
    if OVERRIDE_BASE_URL:
        return OVERRIDE_BASE_URL
    request.getfixturevalue("frontend_proc")
    return FRONTEND_URL


def _fmt_iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _server_now(offset_seconds: float = 0.0) -> datetime:
    return datetime.now(UTC) + timedelta(seconds=SERVER_CLOCK_SKEW_SECONDS + offset_seconds)


def _agent_row(agent_id: int, label: str, status: str) -> dict[str, object]:
    return {
        "agent_id": agent_id,
        "spawner": "user",
        "fork_source_agent_id": None,
        "status": status,
        "spawned_at": "2026-12-04T00:00:00.000Z",
        "last_active_at": "2026-12-04T00:00:00.000Z",
        "last_inbound_at": "2026-12-04T00:00:00.000Z",
        "label": label,
        "machine": "test-host",
        "harness": "meiva",
        "capabilities": asdict(harness_capabilities("meiva")),
        "supports_vision": True,
        "display_to_user": True,
        "has_unread_user_messages": False,
        "liveness_state": "online",
        "observation": {
            "machine_probe_at": None,
            "machine_probe_valid_until": None,
            "runtime_owner": "host",
        },
    }


def _v2_event(
    *,
    agent_id: int,
    seq: int,
    kind: str,
    started_at: str,
    ended_at: str,
    body: dict[str, object],
    turn_id: str | None = "turn-1",
    block_id: str | None = None,
) -> dict[str, object]:
    return {
        "schema_version": 2,
        "agent_id": agent_id,
        "seq": str(seq),
        "epoch": 1,
        "context_id": f"ctx-{agent_id}",
        "kind": kind,
        "source_key": f"sk-{agent_id}-{seq}",
        "turn_id": turn_id,
        "block_id": block_id,
        "provenance": "native",
        "started_at": started_at,
        "ended_at": ended_at,
        "body_state": "available",
        "body": body,
    }


def _draft_block(
    *,
    block_id: str,
    kind: str,
    text: str,
    delta_seq: str,
    started_at: str,
    ended_at: str | None = None,
    done: bool = False,
) -> dict[str, object]:
    return {
        "turn_id": "turn-1",
        "block_id": block_id,
        "kind": kind,
        "text": text,
        "delta_seq": delta_seq,
        "done": done,
        "started_at": started_at,
        "ended_at": ended_at,
    }


def _draft_event(
    *,
    block_id: str,
    kind: str,
    delta_seq: str,
    op: str,
    text: str,
    started_at: str,
    ended_at: str | None = None,
    done: bool = False,
) -> dict[str, object]:
    return {
        "role": "timeline_draft",
        "agent_id": 1,
        "epoch": 1,
        "context_id": "ctx-1",
        "turn_id": "turn-1",
        "block_id": block_id,
        "kind": kind,
        "delta_seq": delta_seq,
        "op": op,
        "text": text,
        "done": done,
        "started_at": started_at,
        "ended_at": ended_at,
    }


@dataclass
class _V2BackendState:
    agent1_status: str = "running"
    active_turn_id: str | None = "turn-1"
    active_turn_started_at: str | None = None
    delivery_mode: str = "prefix"
    items: list[dict[str, object]] = field(default_factory=list)
    active_drafts: list[dict[str, object]] = field(default_factory=list)
    agent2_items: list[dict[str, object]] = field(default_factory=list)
    after_seq_requests: list[str] = field(default_factory=list)

    def head_seq(self) -> str:
        return str(max((int(str(it["seq"])) for it in self.items), default=0))

    def timeline_page_for(self, agent_id: int, after_seq: str | None) -> dict[str, object]:
        now_iso = _fmt_iso(_server_now())
        if agent_id == 2:
            head = str(max((int(str(it["seq"])) for it in self.agent2_items), default=0))
            items = (
                [it for it in self.agent2_items if int(str(it["seq"])) > int(after_seq)]
                if after_seq is not None
                else list(self.agent2_items)
            )
            return {
                "route": "v2",
                "head_seq": head,
                "scanned_through": head,
                "retention_floor": "0",
                "active_context_id": "ctx-2",
                "active_epoch": 1,
                "active_turn_id": None,
                "active_turn_started_at": None,
                "server_now": now_iso,
                "fence": [],
                "fence_after_seq": None,
                "older_before_seq": None,
                "reset_window": False,
                "quote_eligible": [],
                "delivery_mode": "prefix",
                "active_drafts": [],
                "items": items,
            }
        head = self.head_seq()
        if after_seq is not None:
            self.after_seq_requests.append(after_seq)
            items = [it for it in self.items if int(str(it["seq"])) > int(after_seq)]
        else:
            items = list(self.items)
        return {
            "route": "v2",
            "head_seq": head,
            "scanned_through": head,
            "retention_floor": "0",
            "active_context_id": "ctx-1",
            "active_epoch": 1,
            "active_turn_id": self.active_turn_id,
            "active_turn_started_at": self.active_turn_started_at,
            "server_now": now_iso,
            "fence": [],
            "fence_after_seq": None,
            "older_before_seq": None,
            "reset_window": False,
            "quote_eligible": [],
            "delivery_mode": self.delivery_mode,
            "active_drafts": list(self.active_drafts),
            "items": items,
        }


def _open_v2_page(browser: Browser, base_url: str, state: _V2BackendState) -> Page:
    ctx = new_context(browser, 1280)
    page = ctx.new_page()
    page.add_init_script(_SCRIPTED_V2_SSE_JS)

    def _route(route: Route) -> None:
        parsed = urlsplit(route.request.url)
        path = parsed.path
        qs = parse_qs(parsed.query)
        a1 = _agent_row(1, "worker-one", state.agent1_status)
        a2 = _agent_row(2, "worker-two", "idling")
        body = _stub_response(path, qs, a1, a2, state)
        if body is not None:
            route.fulfill(status=200, content_type="application/json", body=json.dumps(body))
        else:
            route.fulfill(status=404, body='{"detail": "stub: unknown endpoint"}')

    page.route("**/api/**", _route)
    page.goto(f"{base_url}/?agent_id=1", wait_until="domcontentloaded")
    page.wait_for_function(
        "() => window.__meivaV2Sse && window.__meivaV2Sse.ready()", timeout=15_000
    )
    return page


_EMPTY_TOKEN_USAGE: dict[str, int] = {
    "input_tokens": 0,
    "output_tokens": 0,
    "reasoning_tokens": 0,
    "max_context_tokens": 0,
    "soft_compact_tokens": 0,
    "hard_compact_tokens": 0,
}

_STATIC_API_STUBS: dict[str, object] = {
    "/api/auth/check": {"authenticated": True},
    "/api/settings": {"settings": [{"key": "behavior.replySuggestions", "value": False}]},
    "/api/agents/1/token-usage": _EMPTY_TOKEN_USAGE,
    "/api/agents/2/token-usage": _EMPTY_TOKEN_USAGE,
    "/api/agents/1/pending": [],
    "/api/agents/2/pending": [],
    "/api/agents/1/user-messages": {"mode": "prefix", "seen_id": 0, "items": []},
    "/api/agents/2/user-messages": {"mode": "prefix", "seen_id": 0, "items": []},
    "/api/agents/1/to-user": {
        "content": None,
        "version": None,
        "modified_at": None,
        "legacy_html": False,
    },
    "/api/agents/2/to-user": {
        "content": None,
        "version": None,
        "modified_at": None,
        "legacy_html": False,
    },
    "/api/questions/open": [],
    "/api/alerts/firing": {"alerts": [], "count": 0},
    "/api/config": {"fields": []},
    "/api/system": {"cpu_percent": 0, "mem_percent": 0, "disk_percent": 0},
}


def _stub_response(
    path: str,
    qs: dict[str, list[str]],
    a1: dict[str, object],
    a2: dict[str, object],
    state: _V2BackendState,
) -> object | None:
    if path in _STATIC_API_STUBS:
        return _STATIC_API_STUBS[path]
    if path == "/api/agents/roster":
        return {"agents": [a1, a2], "ancestors": []}
    if path == "/api/agents":
        return {"agents": [a1, a2], "next_cursor": None}
    if path in {"/api/agents/1", "/api/agents/2"}:
        row = a1 if path.endswith("/1") else a2
        return {
            **row,
            "questions_awaiting_response": [],
            "fork_source_checkpoint_id": None,
            "last_probe_at": None,
        }
    if path in {"/api/agents/1/timeline/v2", "/api/agents/2/timeline/v2"}:
        agent_id = 1 if "/1/" in path else 2
        return state.timeline_page_for(agent_id, qs.get("after_seq", [None])[0])
    return None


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


def _emit_sse(page: Page, ch: str, events: object) -> int:
    delivered: int = page.evaluate(
        "([channel, payload]) => window.__meivaV2Sse.emit(channel, payload)",
        [ch, events],
    )
    return delivered


def _assert_monotonic_across_reload_switch_reconnect(page: Page, baseline: int) -> int:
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
    turn_start = _fmt_iso(_server_now(-12.0))
    state = _V2BackendState(
        agent1_status="running",
        active_turn_id="turn-1",
        active_turn_started_at=turn_start,
        items=[
            _v2_event(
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
            _v2_event(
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
    page = _open_v2_page(playwright_browser, frontend_target, state)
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
            _draft_block(
                block_id="blk-reason-1",
                kind="reasoning",
                text="Analyzing the invariant...",
                delta_seq="1",
                started_at=turn_start,
            )
        ]
        assert (
            _emit_sse(
                page,
                "all",
                _draft_event(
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

        after_reconnect = _assert_monotonic_across_reload_switch_reconnect(page, after_draft)

        block1_end = _fmt_iso(_server_now())
        state.items.append(
            _v2_event(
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
            _draft_block(
                block_id="blk-code-2",
                kind="tool_call",
                text="print('ok')",
                delta_seq="1",
                started_at=block1_end,
            )
        ]
        _emit_sse(
            page,
            "all",
            [
                _draft_event(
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

        turn_end = _fmt_iso(_server_now(1.0))
        state.items.append(
            _v2_event(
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
        _emit_sse(
            page,
            "all",
            {"role": "timeline_head", "agent_id": 1, "head_seq": "3", "freshness": "fresh"},
        )
        _emit_sse(page, "global", {"role": "agent_updated", "agent_id": 1})
        expect(title).to_have_text(WORKED_TEXT, timeout=5_000)
        worked_seconds = _parse_seconds(title.inner_text(), WORKED_TEXT)
        assert worked_seconds >= after_block_end, (
            f"Worked for regressed below last Working for: {after_block_end}s -> {worked_seconds}s"
        )
    finally:
        page.context.close()


def test_i3_idle_agent_stops_working_and_ticking_even_when_store_has_unclosed_turn(
    playwright_browser: Browser,
    frontend_target: str,
) -> None:
    t0_dt = _server_now(-15.0)
    t0 = _fmt_iso(t0_dt)
    t1 = _fmt_iso(t0_dt + timedelta(seconds=6))
    state = _V2BackendState(
        agent1_status="running",
        active_turn_id="turn-open",
        active_turn_started_at=t0,
        items=[
            _v2_event(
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
            _v2_event(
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
    page = _open_v2_page(playwright_browser, frontend_target, state)
    try:
        title = page.locator(TURN_TITLE).last
        running_s = _read_working(title)
        assert running_s >= 13

        state.agent1_status = "idling"
        assert _emit_sse(page, "global", {"role": "agent_updated", "agent_id": 1}) >= 1
        expect(title).to_have_text(WORKED_TEXT, timeout=5_000)
        settled_label = title.inner_text().strip()
        assert settled_label == "Worked for 6s"
        page.wait_for_timeout(TICK_WAIT_MS)
        assert title.inner_text().strip() == settled_label, (
            "clock kept ticking after agent went idling"
        )
    finally:
        page.context.close()


def test_delta_seq_gap_refetches_immediately_without_blanking_draft(
    playwright_browser: Browser,
    frontend_target: str,
) -> None:
    t0 = _fmt_iso(_server_now(-5.0))
    state = _V2BackendState(
        agent1_status="running",
        active_turn_id="turn-1",
        active_turn_started_at=t0,
        delivery_mode="naive",
        items=[
            _v2_event(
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
            _draft_block(
                block_id="blk-reply-gap",
                kind="reply",
                text="Visible before gap",
                delta_seq="1",
                started_at=t0,
            )
        ],
    )
    page = _open_v2_page(playwright_browser, frontend_target, state)
    try:
        expect(page.get_by_text("Visible before gap")).to_be_visible(timeout=5_000)
        before_refetches = len(state.after_seq_requests)

        state.active_drafts = [
            _draft_block(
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
            _emit_sse(
                page,
                "all",
                _draft_event(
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
