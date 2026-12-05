from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import Browser, Page, Route
from pydantic import TypeAdapter

from base.api_contracts.agent_contract import harness_capabilities
from base.host.boundary.json_values import is_object_dict, is_object_list
from tests.e2e._timeline import fixture_timeline_page
from tests.e2e.visual.stubbed_home import new_context

BROWSER_CLOCK_SKEW = timedelta(minutes=3)
SCENARIO_PATH = (
    Path(__file__).resolve().parents[2]
    / "fixtures"
    / "runtime_timeline"
    / "i3_working_clock_scenario.json"
)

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
  const targets = (channel) => streams.filter(channel === "global" ? isGlobal : isV2All);
  window.EventSource = ScriptedV2EventSource;
  window.__meivaV2Sse = {
    ready: (channel = "all") => targets(channel).some((s) =>
      s.readyState === ScriptedV2EventSource.OPEN &&
      (!!s.onmessage || (s._listeners["message"] || []).length > 0)
    ),
    openCount: () => v2OpenCount,
    emit: (ch, events) => {
      const batch = Array.isArray(events) ? events : [events];
      let delivered = 0;
      for (const s of targets(ch)) {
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

_CLOCK_OBSERVER_JS = """
(() => {
  const SELECTOR =
    '[data-testid="turn-toggle"], [data-testid="pending-live-activity-window"], [data-testid="worked-activity-window"]';
  const records = [];
  let lastSnapshot = "";
  const sample = () => {
    const nodes = document.querySelectorAll(SELECTOR);
    if (!nodes.length) return;
    const entries = [];
    for (const el of nodes) {
      const turnEl = el.closest("[data-turn-id]");
      const testid = el.getAttribute("data-testid") || "";
      const key = turnEl ? turnEl.getAttribute("data-turn-id") || testid : testid;
      const text = (el.textContent || "").trim();
      if (text) entries.push({ key, testid, text });
    }
    if (!entries.length) return;
    const sig = JSON.stringify(entries);
    if (sig === lastSnapshot) return;
    lastSnapshot = sig;
    for (const entry of entries) records.push(entry);
  };
  const start = () => {
    sample();
    const root = document.documentElement || document;
    const obs = new MutationObserver(sample);
    obs.observe(root, { subtree: true, childList: true, characterData: true });
    window.__clockTrace = {
      drain: () => {
        sample();
        return records.splice(0, records.length);
      },
    };
  };
  if (document.documentElement) start();
  else document.addEventListener("DOMContentLoaded", start, { once: true });
})();
"""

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
    "/api/questions/open": [],
    "/api/alerts/firing": {"alerts": [], "count": 0},
    "/api/config": {"fields": []},
    "/api/system": {"cpu_percent": 0, "mem_percent": 0, "disk_percent": 0},
}


_AGENT_API_STUBS: dict[str, object] = {
    "token-usage": _EMPTY_TOKEN_USAGE,
    "pending": [],
    "user-messages": {"mode": "prefix", "seen_id": 0, "items": []},
    "to-user": {
        "content": None,
        "version": None,
        "modified_at": None,
        "legacy_html": False,
    },
}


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


@dataclass(frozen=True)
class I3Scenario:
    agent_id: int
    pages: dict[str, dict[str, object]]
    sse_frames: list[dict[str, object]]
    agent_updated: dict[str, object]

    @property
    def other_agent_id(self) -> int:
        return self.agent_id + 1

    def block_frames(self, block_id: str) -> list[dict[str, object]]:
        return [frame for frame in self.sse_frames if frame.get("block_id") == block_id]

    def draft_sequence(self, stage: str, block_id: str) -> int:
        drafts = self.pages[stage]["active_drafts"]
        assert is_object_list(drafts)
        [block] = [
            block for block in drafts if is_object_dict(block) and block.get("block_id") == block_id
        ]
        return int(str(block["delta_seq"]))

    def assert_boundary_rows_hidden(self, page: Page, stage: str) -> None:
        items = self.pages[stage]["items"]
        assert is_object_list(items)
        boundary_ids = [
            str(item["source_key"])
            for item in items
            if is_object_dict(item) and item["kind"] in ("turn_opened", "turn_ended")
        ]
        assert boundary_ids
        for boundary_id in boundary_ids:
            assert page.locator(f'[data-item-id="{boundary_id}"]').count() == 0

    def head(self, stage: str) -> dict[str, object]:
        head_seq = self.pages[stage]["head_seq"]
        [frame] = [frame for frame in self.sse_frames if frame.get("head_seq") == head_seq]
        return frame

    def set_browser_clock(self, page: Page, stage: str, *, seconds: int = 0) -> None:
        snapshot_now = datetime.fromisoformat(str(self.pages[stage]["server_now"]))
        page.clock.set_fixed_time(snapshot_now - BROWSER_CLOCK_SKEW + timedelta(seconds=seconds))


def load_i3_scenario() -> I3Scenario:
    return TypeAdapter(I3Scenario).validate_json(SCENARIO_PATH.read_bytes())


@dataclass
class V2BackendState:
    scenario: I3Scenario
    stage: str = "initial_empty_block"
    status: str = "running"
    after_seq_requests: list[str] = field(default_factory=list)

    def timeline_page_for(self, after_seq: str | None) -> dict[str, object]:
        snapshot = self.scenario.pages[self.stage]
        if after_seq is None:
            return snapshot
        self.after_seq_requests.append(after_seq)
        items = snapshot["items"]
        assert is_object_list(items)
        return {
            **snapshot,
            "items": [
                item
                for item in items
                if is_object_dict(item) and int(str(item["seq"])) > int(after_seq)
            ],
        }


def _stub_response(
    path: str,
    qs: dict[str, list[str]],
    a1: dict[str, object],
    a2: dict[str, object],
    state: V2BackendState,
) -> object | None:
    if path in _STATIC_API_STUBS:
        return _STATIC_API_STUBS[path]
    if path == "/api/agents/roster":
        return {"agents": [a1, a2], "ancestors": []}
    if path == "/api/agents":
        return {"agents": [a1, a2], "next_cursor": None}
    primary = f"/api/agents/{state.scenario.agent_id}"
    secondary = f"/api/agents/{state.scenario.other_agent_id}"
    if path in {primary, secondary}:
        row = a1 if path == primary else a2
        return {
            **row,
            "questions_awaiting_response": [],
            "fork_source_checkpoint_id": None,
            "last_probe_at": None,
        }
    if path == f"{primary}/timeline/v2":
        return state.timeline_page_for(qs.get("after_seq", [None])[0])
    if path == f"{secondary}/timeline/v2":
        return fixture_timeline_page([], agent_id=state.scenario.other_agent_id, unmigrated=True)
    parent, _, resource = path.rpartition("/")
    return _AGENT_API_STUBS.get(resource) if parent in {primary, secondary} else None


def open_v2_page(browser: Browser, base_url: str, state: V2BackendState) -> Page:
    ctx = new_context(browser, 1280)
    page = ctx.new_page()
    state.scenario.set_browser_clock(page, state.stage)
    _ = page.add_init_script(_SCRIPTED_V2_SSE_JS)
    _ = page.add_init_script(_CLOCK_OBSERVER_JS)

    def _route(route: Route) -> None:
        parsed = urlsplit(route.request.url)
        a1 = _agent_row(state.scenario.agent_id, "worker-one", state.status)
        a2 = _agent_row(state.scenario.other_agent_id, "worker-two", "idling")
        body = _stub_response(parsed.path, parse_qs(parsed.query), a1, a2, state)
        if body is not None:
            route.fulfill(status=200, content_type="application/json", body=json.dumps(body))
        else:
            route.fulfill(status=404, body='{"detail": "stub: unknown endpoint"}')

    _ = page.route("**/api/**", _route)
    _ = page.goto(f"{base_url}/?agent_id={state.scenario.agent_id}", wait_until="domcontentloaded")
    _ = page.wait_for_function(
        "() => window.__meivaV2Sse && window.__meivaV2Sse.ready()", timeout=15_000
    )
    return page


def emit_sse(page: Page, ch: str, events: object) -> int:
    _ = page.wait_for_function(
        "channel => window.__meivaV2Sse?.ready(channel)", arg=ch, timeout=15_000
    )
    delivered: int = page.evaluate(
        "([channel, payload]) => window.__meivaV2Sse.emit(channel, payload)",
        [ch, events],
    )
    return delivered


def drain_clock_trace(page: Page, sink: list[dict[str, str]]) -> None:
    batch: list[dict[str, str]] = page.evaluate(
        "() => (window.__clockTrace ? window.__clockTrace.drain() : [])"
    )
    sink.extend(batch)
