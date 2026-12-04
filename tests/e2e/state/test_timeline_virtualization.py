from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Protocol, TypedDict, cast
from urllib.parse import parse_qs, urlparse

import pytest
from playwright.sync_api import Route
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from tests.e2e._timeline import (
    assert_timeline_surface,
    fixture_item_key,
    fixture_timeline_page,
    move_to_top_and_read_anchor,
    wait_for_parked_tail,
)
from tests.e2e.fixture_environment import E2EEnv

ITEM_COUNT = 1200
FRAME_SAMPLE_ROUNDS = 3
# meiva:link tests/docs/tests.md
FRAME_P95_BUDGET_MS = 40


class _CDPSession(Protocol):
    def send(self, method: str) -> dict[str, object]: ...


class _BoundedSample(TypedDict):
    mountedRows: int
    maxMountedRows: int
    spacerCount: int
    frameP95Ms: float
    frameP95RoundsMs: list[float]
    frameMaxMs: float
    frameMaxRoundsMs: list[float]


def _serve_deep_history(
    route: Route,
    tail: Mapping[str, object],
    older: Mapping[str, object],
    older_requests: list[str],
) -> None:
    selection = parse_qs(urlparse(route.request.url).query)
    if "before_seq" in selection:
        older_requests.append(route.request.url)
        route.fulfill(json=older)
    elif "after_seq" in selection:
        route.fulfill(json={**tail, "items": []})
    else:
        route.fulfill(json=tail)


def _assert_bounded_sample(sample: _BoundedSample, kind: str) -> None:
    assert sample["mountedRows"] < 80, sample
    assert sample["maxMountedRows"] < 80, sample
    assert sample["spacerCount"] >= 1, sample
    assert len(sample["frameP95RoundsMs"]) == FRAME_SAMPLE_ROUNDS, sample
    assert len(sample["frameMaxRoundsMs"]) == FRAME_SAMPLE_ROUNDS, sample
    assert sample["frameP95Ms"] == min(sample["frameP95RoundsMs"]), sample
    assert (
        sample["frameMaxMs"]
        == sample["frameMaxRoundsMs"][sample["frameP95RoundsMs"].index(sample["frameP95Ms"])]
    ), sample
    if kind == "agent_chat":
        assert sample["frameP95Ms"] < FRAME_P95_BUDGET_MS, (
            f"frame p95 rounds (ms): {sample['frameP95RoundsMs']}",
            sample,
        )


@pytest.mark.scenario("tests.e2e.fakes.scenarios.message_flow:build")
@pytest.mark.parametrize("kind", ["agent_chat", "mixed_turns"])
def test_parked_deep_history_mounts_a_bounded_window(e2e_env: E2EEnv, kind: str) -> None:
    page = e2e_env.page
    items = [
        {
            "item_id": f"{index}.0",
            "kind": "agent_reasoning"
            if (kind == "mixed_turns" and index % 2 == 1)
            else "agent_chat",
            "payload": f"Deep history reply {index}",
            "source": None,
            "created_at": "2026-09-25T00:00:00Z",
            "inbound_id": None,
            "show_timestamp": False,
        }
        for index in range(1, ITEM_COUNT + 1)
    ]
    tail = fixture_timeline_page(
        items[-50:],
        agent_id=e2e_env.agent_id,
        first=ITEM_COUNT - 49,
        has_more=True,
    )
    older = fixture_timeline_page(items[:-50], agent_id=e2e_env.agent_id, head=ITEM_COUNT)
    older_requests: list[str] = []

    page.route(
        re.compile(r"/api/agents/\d+/timeline/v2(?:\?|$)"),
        lambda route: _serve_deep_history(route, tail, older, older_requests),
    )
    page.goto(e2e_env.agent_url)
    page.wait_for_selector('[data-testid="sse-ready"]', state="attached", timeout=15_000)
    wait_for_parked_tail(
        page,
        item_id=fixture_item_key(f"{ITEM_COUNT}.0"),
        payload=f"Deep history reply {ITEM_COUNT}",
    )
    anchor = move_to_top_and_read_anchor(page)
    history_button = page.get_by_test_id("load-older-keyboard")
    history_button.focus()
    history_button.press("Enter")
    # meiva:note
    # A fixed sleep stands in for "the prepend landed", and it is not the
    # signal: the route handler appends to `older_requests` and the assertions
    # below read the real post-paging height, so this number only sets their
    # deadline. Do not touch it while this test is green - shortening it turns a
    # budget miss into a red that names the wrong layer, and lengthening it hides
    # the regression the assertions exist for. When this test goes red, replace
    # it with the three-layer shape from `tests/e2e/_timeline.py` (premise,
    # mounted rank, readable payload, each with its own budget) rather than
    # retuning the number (#5679).
    # meiva:link ui/web/src/docs/frontend-components/timeline-view/bounded-window.md
    page.wait_for_timeout(1500)
    assert older_requests, "keyboard paging did not request older history"
    assert (
        page.evaluate(
            "document.querySelector('[role=log]')?.closest('[data-slot=scroll-area-viewport]')?.scrollHeight"
        )
        > 50_000
    ), "deep history did not land"
    landed_offset = page.evaluate(
        """id => {
      const viewport = document.querySelector('[role=log]')?.closest('[data-slot=scroll-area-viewport]');
      const row = viewport?.querySelector(`.timeline-item[data-item-id="${CSS.escape(id)}"]`);
      return viewport && row ? row.getBoundingClientRect().top - viewport.getBoundingClientRect().top : null;
    }""",
        anchor["id"],
    )
    assert landed_offset is not None, (
        "the reading anchor was released during prepend",
        anchor,
        page.evaluate("""() => ({
          rows: [...document.querySelectorAll('.timeline-item')].map(n => n.dataset.itemId),
          spacers: [...document.querySelectorAll('[data-timeline-spacer]')].map(n => [n.dataset.timelineSpacer, n.clientHeight]),
          scrollTop: document.querySelector('[role=log]')?.closest('[data-slot=scroll-area-viewport]')?.scrollTop,
        })"""),
    )
    assert abs(landed_offset - anchor["viewportOffsetPx"]) < 3, (anchor, landed_offset)
    sample = page.evaluate(
        """async (roundCount) => {
      const viewport = document.querySelector('[role=log]')?.closest('[data-slot=scroll-area-viewport]');
      if (!viewport) throw new Error('timeline viewport missing');
      const frameP95RoundsMs = [];
      const frameMaxRoundsMs = [];
      let maxMountedRows = 0;
      for (let round = 0; round < roundCount; round++) {
        const frames = [];
        await new Promise((resolve) => {
          let frame = 0;
          let previous = 0;
          function step(now) {
            if (previous && frame >= 20) frames.push(now - previous);
            previous = now;
            viewport.scrollTop = Math.min(viewport.scrollHeight - viewport.clientHeight, frame * 120);
            maxMountedRows = Math.max(maxMountedRows, viewport.querySelectorAll('.timeline-item').length);
            frame++;
            if (frame < 140) requestAnimationFrame(step);
            else resolve();
          }
          requestAnimationFrame(step);
        });
        frames.sort((a, b) => a - b);
        frameP95RoundsMs.push(frames[Math.floor(frames.length * 0.95)]);
        frameMaxRoundsMs.push(frames[frames.length - 1]);
      }
      const bestRound = frameP95RoundsMs.indexOf(Math.min(...frameP95RoundsMs));
      return {
        viewportHeight: viewport.clientHeight,
        totalItems: 1200,
        mountedRows: viewport.querySelectorAll('.timeline-item').length,
        maxMountedRows,
        attachedNodes: viewport.querySelectorAll('*').length,
        spacerCount: viewport.querySelectorAll('[data-timeline-spacer]').length,
        scrollHeight: viewport.scrollHeight,
        frameP95Ms: frameP95RoundsMs[bestRound],
        frameP95RoundsMs,
        frameMaxMs: frameMaxRoundsMs[bestRound],
        frameMaxRoundsMs,
      };
    }""",
        FRAME_SAMPLE_ROUNDS,
    )
    # meiva:note
    # The sample above is the load that exposed the regression this guards; the helper names the
    # layer (surface gone / boundary took over) instead of a null `.closest` from a later step.
    assert_timeline_surface(page)
    cdp = cast(_CDPSession, page.context.new_cdp_session(page))
    cdp.send("Performance.enable")
    metrics = cast(list[dict[str, float | str]], cdp.send("Performance.getMetrics")["metrics"])
    sample["jsHeapUsedBytes"] = next(
        metric["value"] for metric in metrics if metric["name"] == "JSHeapUsedSize"
    )
    sample["prependAnchorDeltaPx"] = landed_offset - anchor["viewportOffsetPx"]
    if kind == "agent_chat" and (output := os.environ.get("MEIVA_TIMELINE_BENCH_OUT")):
        Path(output).write_text(json.dumps(sample, indent=2, sort_keys=True) + "\n")
    _assert_bounded_sample(sample, kind)

    before_click = page.evaluate("""() => {
      const viewport = document.querySelector('[role=log]').closest('[data-slot=scroll-area-viewport]');
      const descriptor = Object.getOwnPropertyDescriptor(Element.prototype, 'scrollTop');
      window.__timelineBottomWrites = [];
      Object.defineProperty(viewport, 'scrollTop', {
        get() { return descriptor.get.call(this); },
        set(top) {
          window.__timelineBottomWrites.push({ top, previous: descriptor.get.call(this) });
          descriptor.set.call(this, top);
        },
      });
      return { top: viewport.scrollTop, distance: viewport.scrollHeight - viewport.clientHeight - viewport.scrollTop };
    }""")
    assert before_click["distance"] > 600, before_click
    page.get_by_role("button", name="Scroll down", exact=True).click()
    tail_key = fixture_item_key(f"{ITEM_COUNT}.0")
    at_bottom = """tailId => {
      const viewport = document.querySelector('[role=log]').closest('[data-slot=scroll-area-viewport]');
      const tail = viewport.querySelector(`.timeline-item[data-item-id="${tailId}"]`);
      return tail && viewport.scrollHeight - viewport.clientHeight - viewport.scrollTop <= 1 &&
        tail.getBoundingClientRect().bottom <= viewport.getBoundingClientRect().bottom + 1;
    }"""
    try:
        page.wait_for_function(at_bottom, arg=tail_key, timeout=10_000)
    except PlaywrightTimeoutError as exc:
        result = page.evaluate("""() => {
          const viewport = document.querySelector('[role=log]').closest('[data-slot=scroll-area-viewport]');
          return { top: viewport.scrollTop, distance: viewport.scrollHeight - viewport.clientHeight - viewport.scrollTop,
            writes: window.__timelineBottomWrites.slice(0, 10) };
        }""")
        raise AssertionError(
            ("bottom button did not reach the tail", before_click, result)
        ) from exc
    page.evaluate(
        """tailId => {
      document.querySelector(`.timeline-item[data-item-id="${tailId}"]`).style.paddingBottom = '200px';
    }""",
        tail_key,
    )
    page.wait_for_function(at_bottom, arg=tail_key, timeout=10_000)
