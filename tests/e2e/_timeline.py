# meiva:note
# A bare text wait reports one symptom for four different states: the display
# mode never applied (a collapsed block renders no row and no payload), the
# virtual window never moved to the newest rank, the reader was left above the
# tail, or the payload has not painted yet. These helpers wait on each layer
# with its own budget and raise with the DOM snapshot that names the one that
# failed, so a red run carries its own diagnosis.
# meiva:link ui/web/src/docs/frontend-components/timeline-view/bounded-window.md

from __future__ import annotations

from base64 import urlsafe_b64encode
from collections.abc import Mapping, Sequence
from hashlib import sha256
from typing import Any

from playwright.sync_api import Page
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from tests.e2e._credentials import gateway_get

# meiva:note
# Budgets measured from `sse-ready` to the newest row: 0.8-1.3 s on an idle
# 16-core host, 8.2 s under 16x CPU throttling, 19.4 s under 32x, where the page
# load rather than the mount is what grows. The premise is retried once instead
# of waited out, which keeps both budgets short enough to fail fast and bounds a
# stuck mount at two attempts rather than one long wait.
# meiva:link ui/web/src/docs/frontend-components/timeline-view/bounded-window.md
PREMISE_TIMEOUT_MS = 10_000
PIN_TIMEOUT_MS = 5_000

_VIEW_KINDS = {
    "input": "inbound_chat",
    "reply": "agent_chat",
    "reasoning": "agent_reasoning",
    "tool_call": "agent_code",
    "tool_result": "code_output",
    "attachment": "attach",
    "prompt": "system_prompt",
    "system_return": "system_marker",
    "standing_note": "system_marker",
    "harness_switch": "system_marker",
}


def observe_browser_timeline_reads(page: Page) -> None:
    page.add_init_script(
        r"""(() => {
          const fetch = window.fetch;
          const entries = Object.create(null);
          const entryFor = (agent) => entries[agent] ??= {
            pending: 0, tail: false, compactDone: false, scannedAfterCompact: null
          };
          window.__e2eTimelineReads = entries;
          const EventStream = window.EventSource;
          window.EventSource = class extends EventStream {
            constructor(...args) {
              super(...args);
              this.addEventListener("message", ({ data }) => {
                const frame = JSON.parse(data);
                const events = Array.isArray(frame) ? frame : (frame.events ?? [frame]);
                for (const event of events) {
                  if (event.role === "compact_done") entryFor(event.agent_id).compactDone = true;
                }
              });
            }
          };
          window.fetch = async function(input, init) {
            const url = new URL(input instanceof Request ? input.url : input, location.href);
            const agent = url.pathname.match(/^\/api\/agents\/(\d+)\/timeline\/v2$/)?.[1];
            if (agent === undefined) return fetch.call(this, input, init);
            const entry = entryFor(agent);
            const afterCompact = entry.compactDone && url.searchParams.has("after_seq");
            entry.pending += 1;
            try {
              const response = await fetch.call(this, input, init);
              if (!response.ok) {
                entry.pending -= 1;
                return response;
              }
              const json = response.json.bind(response);
              response.json = async (...args) => {
                let data;
                try {
                  data = await json(...args);
                  return data;
                } finally {
                  setTimeout(() => {
                    if (data !== undefined) {
                      if (url.search === "") entry.tail = true;
                      if (afterCompact &&
                          (entry.scannedAfterCompact === null ||
                           BigInt(data.scanned_through) > BigInt(entry.scannedAfterCompact))) {
                        entry.scannedAfterCompact = data.scanned_through;
                      }
                    }
                    entry.pending -= 1;
                  }, 0);
                }
              };
              return response;
            } catch (error) {
              entry.pending -= 1;
              throw error;
            }
          };
        })()"""
    )


def read_timeline(
    gateway_url: str,
    agent_id: int,
    *,
    limit: int = 1_000,
    timeout: float = 90.0,
) -> list[dict[str, Any]]:
    url = f"{gateway_url}/api/agents/{agent_id}/timeline/v2"
    pages: list[list[dict[str, Any]]] = []
    before: str | None = None
    remaining = limit
    while remaining > 0:
        params: dict[str, str | int] = {"limit": min(remaining, 128)}
        if before is not None:
            params["before_seq"] = before
        response = gateway_get(url, params=params, timeout=timeout)
        response.raise_for_status()
        page = response.json()
        events = page["items"]
        pages.append(events)
        remaining -= len(events)
        older = page["older_before_seq"]
        if older is None:
            break
        assert before is None or int(older) < int(before)
        before = older
    return [
        item
        for events in reversed(pages)
        for event in events
        if (item := _project_timeline_item(event)) is not None
    ]


def _project_timeline_item(event: dict[str, Any]) -> dict[str, Any] | None:
    body = event.get("body")
    if not body or "text" not in body:
        return None
    event_kind = event["kind"]
    if event_kind == "compact":
        kind = (
            "inbound_compact_request"
            if body["compact_kind"] == "request"
            else "inbound_compact_summary"
        )
    else:
        kind = _VIEW_KINDS.get(event_kind)
    if kind is None:
        return None
    return {
        **body,
        "kind": kind,
        "payload": body["text"],
        "item_id": event["source_key"],
        "reading_locator": f"runtime:v2:{event['seq']}",
        "source": body.get("source")
        or ("harness_switch" if event_kind == "harness_switch" else None),
        "started_at": event.get("started_at"),
        "ended_at": event.get("ended_at"),
    }


_FIXTURE_KINDS = {value: key for key, value in _VIEW_KINDS.items()} | {
    "system_marker": "system_return",
    "inbound_compact_request": "compact",
    "inbound_compact_summary": "compact",
}
_FIXTURE_NOW = "2026-08-07T00:01:00.000Z"


def fixture_item_key(item_id: str) -> str:
    return urlsafe_b64encode(sha256(item_id.encode()).digest()).decode().rstrip("=")


def _fixture_event(item: Mapping[str, object], seq: int, agent_id: int) -> dict[str, object]:
    view_kind = str(item["kind"])
    kind = _FIXTURE_KINDS[view_kind]
    if item.get("source") == "harness_switch":
        kind = "harness_switch"
    body_type = "text" if kind in ("prompt", "system_return", "harness_switch") else kind
    body = {
        key: item[key]
        for key in (
            "source",
            "created_at",
            "inbound_id",
            "images",
            "show_timestamp",
            "publication_key",
            "quote",
        )
        if key in item
    }
    body.update(type=body_type, text=item["payload"])
    if kind == "reply":
        body["user_facing"] = item.get("user_facing", True)
    if kind == "compact":
        body["compact_kind"] = "request" if view_kind.endswith("request") else "summary"
    source_identity = {
        key: item[source]
        for key, source in (
            ("message_id", "source_message_id"),
            ("inbound_id", "source_inbound_id"),
            ("block_idx", "source_block_idx"),
        )
        if item.get(source) is not None
    }
    return {
        "schema_version": 2,
        "agent_id": agent_id,
        "seq": str(seq),
        "epoch": 0,
        "context_id": "fixture",
        "kind": kind,
        "source_key": fixture_item_key(str(item["item_id"])),
        "turn_id": None,
        "block_id": None,
        "provenance": "native",
        "started_at": item.get("started_at"),
        "ended_at": item.get("ended_at"),
        "body_state": "available",
        "body": body,
        **({"source_identity": source_identity} if source_identity else {}),
    }


def fixture_timeline_page(
    items: Sequence[Mapping[str, object]],
    *,
    agent_id: int = 1,
    first: int = 1,
    head: int | None = None,
    has_more: bool = False,
    active_turn: bool = False,
    unmigrated: bool = False,
) -> dict[str, object]:
    head = first + len(items) - 1 if head is None else head
    return {
        "head_seq": str(head),
        "retention_floor": "0",
        "scanned_through": str(head),
        "active_epoch": None if unmigrated else 0,
        "active_context_id": None if unmigrated else "fixture",
        "active_turn_id": "fixture-turn" if active_turn else None,
        "active_turn_started_at": _FIXTURE_NOW if active_turn else None,
        "older_before_seq": str(first) if has_more else None,
        "fence": [],
        "fence_after_seq": None,
        "quote_eligible": [
            str(seq)
            for seq, item in enumerate(items, first)
            if item.get("source_message_id") is not None
        ],
        "items": [_fixture_event(item, seq, agent_id) for seq, item in enumerate(items, first)],
        "active_drafts": [],
        "server_now": _FIXTURE_NOW,
        "delivery_mode": "naive",
    }


_PROBE_JS = """(itemId) => {
  const viewport = document.querySelector('[role=log]')?.closest('[data-slot=scroll-area-viewport]');
  const rows = viewport ? [...viewport.querySelectorAll('.timeline-item[data-item-id]')] : [];
  const collapsed = viewport ? [...viewport.querySelectorAll('[data-turn-expanded="false"][data-item-id]')] : [];
  const tail = viewport?.querySelector(`.timeline-item[data-item-id="${CSS.escape(itemId)}"]`);
  const tailBox = tail?.getBoundingClientRect();
  const viewBox = viewport?.getBoundingClientRect();
  return {
    rows: rows.length,
    collapsedRows: collapsed.length,
    firstId: rows.length ? rows[0].dataset.itemId : null,
    lastId: rows.length ? rows[rows.length - 1].dataset.itemId : null,
    tailMounted: Boolean(tail),
    tailVisible: Boolean(tailBox && viewBox && tailBox.bottom <= viewBox.bottom + 1 && tailBox.top >= viewBox.top - 1),
    scrollTop: viewport ? Math.round(viewport.scrollTop) : null,
    scrollHeight: viewport ? Math.round(viewport.scrollHeight) : null,
    clientHeight: viewport ? Math.round(viewport.clientHeight) : null,
    distancePx: viewport ? Math.round(viewport.scrollHeight - viewport.clientHeight - viewport.scrollTop) : null,
    spacers: viewport ? [...viewport.querySelectorAll('[data-timeline-spacer]')].map((node) => node.clientHeight) : [],
  };
}"""


def probe_timeline(page: Page, item_id: str) -> dict[str, Any]:
    return page.evaluate(_PROBE_JS, item_id)


# meiva:note
# The strict "distance to the bottom is zero" assertion stays where the test
# already makes it, after an explicit scroll-to-bottom, so a reader parked a
# little short of the tail still exercises the window here instead of failing.
# meiva:link ui/web/src/docs/frontend-components/timeline-view/sticky-scroll.md
def wait_for_parked_tail(page: Page, item_id: str, payload: str) -> None:
    attempts: list[dict[str, Any]] = []
    for attempt in range(2):
        try:
            page.wait_for_function(
                """() => {
                  const viewport = document.querySelector('[role=log]')
                    ?.closest('[data-slot=scroll-area-viewport]');
                  return Boolean(viewport?.querySelector('.timeline-item[data-item-id]'));
                }""",
                timeout=PREMISE_TIMEOUT_MS,
            )
            break
        except PlaywrightTimeoutError:
            attempts.append(probe_timeline(page, item_id))
            if attempt:
                raise AssertionError(
                    (
                        "the timeline never rendered primary message rows",
                        attempts,
                    )
                ) from None
            page.reload()
            page.wait_for_selector('[data-testid="sse-ready"]', state="attached", timeout=15_000)
    try:
        page.wait_for_function(
            '(id) => Boolean(document.querySelector(`.timeline-item[data-item-id="${CSS.escape(id)}"]`))',
            arg=item_id,
            timeout=PIN_TIMEOUT_MS,
        )
    except PlaywrightTimeoutError:
        raise AssertionError(
            (
                "the newest row never mounted: the window did not move to the newest rank",
                probe_timeline(page, item_id),
            )
        ) from None
    try:
        page.locator(f'.timeline-item[data-item-id="{item_id}"]').get_by_text(
            payload, exact=False
        ).wait_for(state="visible", timeout=PIN_TIMEOUT_MS)
    except PlaywrightTimeoutError:
        raise AssertionError(
            ("the newest payload is mounted but not readable", probe_timeline(page, item_id))
        ) from None


_MOVE_TO_TOP_JS = """() => {
  const viewport = document.querySelector('[role=log]')?.closest('[data-slot=scroll-area-viewport]');
  if (!viewport) throw new Error('timeline viewport missing');
  viewport.scrollTop = Math.max(0, viewport.scrollHeight - viewport.clientHeight - 400);
  viewport.dispatchEvent(new Event('scroll'));
  viewport.scrollTop = 0;
  viewport.dispatchEvent(new Event('scroll'));
}"""

_A_ROW_IN_VIEW_JS = """() => {
  const viewport = document.querySelector('[role=log]')?.closest('[data-slot=scroll-area-viewport]');
  if (!viewport) return false;
  const view = viewport.getBoundingClientRect();
  return [...viewport.querySelectorAll('.timeline-item')].some((row) => {
    const box = row.getBoundingClientRect();
    return box.bottom > view.top && box.top < view.bottom;
  });
}"""

_READ_ANCHOR_JS = """() => {
  const viewport = document.querySelector('[role=log]')?.closest('[data-slot=scroll-area-viewport]');
  const view = viewport.getBoundingClientRect();
  const row = [...viewport.querySelectorAll('.timeline-item')]
    .find((node) => node.getBoundingClientRect().bottom > view.top);
  if (!row) throw new Error('no visible reading anchor');
  return { id: row.dataset.itemId, viewportOffsetPx: row.getBoundingClientRect().top - view.top };
}"""


# meiva:note
# The window re-renders around the new position; until it does, every mounted row
# still sits where the previous window left it, so reading the anchor in the same
# frame returns a row thousands of pixels away from the viewport that a later
# assertion cannot mean anything about (#5678 signature B).
# meiva:link ui/web/src/docs/frontend-components/timeline-view/bounded-window.md
def move_to_top_and_read_anchor(page: Page) -> dict[str, Any]:
    page.evaluate(_MOVE_TO_TOP_JS)
    page.wait_for_function(_A_ROW_IN_VIEW_JS, timeout=PIN_TIMEOUT_MS)
    return page.evaluate(_READ_ANCHOR_JS)


_SURFACE_JS = """() => ({
  timeline: Boolean(document.querySelector('[role=log]')),
  boundary: (document.body.innerText || '').includes('Something went wrong'),
  surfaceText: (document.body.innerText || '').slice(0, 200),
})"""


# meiva:note
# The deep-history scroll sample is the load that exposed a non-converging anchor correction:
# setState looped until React raised its update-depth limit (#185), the section ErrorBoundary
# replaced the timeline, and the next evaluate failed on a null `.closest` that named no layer.
# Assert the surface itself, so the same shape fails where the reason is readable.
# meiva:link ui/web/src/docs/frontend-components/timeline-view/bounded-window.md
def assert_timeline_surface(page: Page) -> None:
    surface = page.evaluate(_SURFACE_JS)
    assert surface["timeline"], ("the timeline surface is gone", surface)
    assert not surface["boundary"], ("an error boundary replaced the timeline", surface)
