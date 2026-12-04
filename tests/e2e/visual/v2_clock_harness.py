from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import Browser, Page, Route

from base.api_contracts.agent_contract import harness_capabilities
from tests.e2e.visual.stubbed_home import new_context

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


def fmt_iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def server_now(offset_seconds: float = 0.0) -> datetime:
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


@dataclass
class V2BackendState:
    agent1_status: str = "running"
    active_turn_id: str | None = "turn-1"
    active_turn_started_at: str | None = None
    delivery_mode: str = "prefix"
    items: list[dict[str, object]] = field(default_factory=list)
    active_drafts: list[dict[str, object]] = field(default_factory=list)
    agent2_items: list[dict[str, object]] = field(default_factory=list)
    after_seq_requests: list[str] = field(default_factory=list)

    @staticmethod
    def event(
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

    @staticmethod
    def draft_block(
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

    @staticmethod
    def draft_event(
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

    def head_seq(self) -> str:
        return str(max((int(str(it["seq"])) for it in self.items), default=0))

    def timeline_page_for(self, agent_id: int, after_seq: str | None) -> dict[str, object]:
        now_iso = fmt_iso(server_now())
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


def open_v2_page(browser: Browser, base_url: str, state: V2BackendState) -> Page:
    ctx = new_context(browser, 1280)
    page = ctx.new_page()
    page.add_init_script(_SCRIPTED_V2_SSE_JS)
    page.add_init_script(_CLOCK_OBSERVER_JS)

    def _route(route: Route) -> None:
        parsed = urlsplit(route.request.url)
        a1 = _agent_row(1, "worker-one", state.agent1_status)
        a2 = _agent_row(2, "worker-two", "idling")
        body = _stub_response(parsed.path, parse_qs(parsed.query), a1, a2, state)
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


def emit_sse(page: Page, ch: str, events: object) -> int:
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
