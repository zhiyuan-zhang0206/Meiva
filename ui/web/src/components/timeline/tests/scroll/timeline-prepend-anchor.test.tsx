import { act, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { BackendTimelineItem } from "@/lib/contracts/types";
import type { OlderLoadOrigin } from "@/lib/timeline/timeline-plan";
import { cleanupTimelineTest, makeItem, renderTimeline as render, timelineLayout } from "../../view/timeline-test-mock";
import { TimelineView } from "../..";
afterEach(cleanupTimelineTest);

const chat = (id: string, payload = id) => makeItem({ item_id: id, kind: "assistant_message", payload });
const prompt = makeItem({ item_id: "0.0", kind: "system_note", note_type: "platform_notice", payload: "prompt", created_at: null });

// meiva:note
// A conversation with older history: `loadOlder` marks the page in flight as the store does, and
// `land` settles it with the rows (and the cursor) the page brought.
function paging(items: BackendTimelineItem[]) {
  let rows = items;
  let hasMoreOlder = true;
  let loadingOlder = false;
  const loadOlder = vi.fn((_origin: OlderLoadOrigin) => { loadingOlder = true; });
  const view = () => (
    <TimelineView items={rows} hasMoreOlder={hasMoreOlder} loadingOlder={loadingOlder} readerLoadingOlder={loadingOlder}
      onLoadOlder={loadOlder} />
  );
  const { rerender } = render(view());
  return {
    loadOlder,
    // meiva:note
    // The store's in-flight flag reaches the view on its next render.
    commit: () => rerender(view()),
    land: (next: BackendTimelineItem[], more = true) => {
      rows = next;
      hasMoreOlder = more;
      loadingOlder = false;
      rerender(view());
    },
  };
}

const viewportOfTimeline = () => {
  const node = document.querySelector<HTMLElement>('[data-slot="scroll-area-viewport"]');
  if (!node) throw new Error("timeline viewport is not mounted");
  return node;
};
const runway = () => viewportOfTimeline().querySelector<HTMLElement>("[data-timeline-runway]")!;
const runwayHeight = () => Number.parseFloat(runway().style.height) || 0;
const spinnerState = () => screen.getByTestId("load-older-spinner").dataset.state;

// meiva:note
// Scrolling up past the top of the loaded rows keeps moving them
// down with the gesture over a blank band that shows the existing ring; the older page then takes
// that band's place without moving anything on screen, and the reader scrolls on. No skeleton.
// The layout model's viewport is 600px, so the runway is 300px; rows sit 12px apart below the log's
// 52px bar-clear padding.
// meiva:link ui/web/src/docs/frontend-components/timeline-view/history-paging.md
describe("the runway above the loaded rows", () => {
  it("opens a tall conversation on its tail with the runway out of view and nothing requested", () => {
    const layout = timelineLayout({ rowHeight: 300 });
    const history = paging([chat("10.0"), chat("11.0"), chat("12.0")]);
    expect(runwayHeight()).toBe(300);
    expect(layout.top()).toBe(layout.naturalEnd());
    expect(layout.top()).toBeGreaterThan(300);
    expect(history.loadOlder).not.toHaveBeenCalled();
  });

  it("opens a short conversation at its top with no blank above it and nothing requested", () => {
    const layout = timelineLayout();
    const history = paging([chat("10.0")]);
    expect(runwayHeight()).toBe(300);
    expect(layout.top()).toBe(300);
    expect(layout.rowTop("10.0")).toBe(52);
    expect(screen.queryByTestId("scroll-to-bottom")).toBeNull();
    // meiva:note
    // The cold fill reads ahead for a short first page in the background; the reader asked nothing.
    expect(history.loadOlder).not.toHaveBeenCalledWith("reader");
  });

  it("keeps scrolling past the first loaded row into a blank band under the existing ring, without a skeleton", () => {
    const layout = timelineLayout({ rowHeight: 300 });
    const history = paging([chat("10.0"), chat("11.0"), chat("12.0")]);
    const tail = layout.top();
    expect(layout.wheel(300 - tail).defaultPrevented).toBe(false);
    expect(layout.rowTop("10.0")).toBe(52);
    expect(history.loadOlder).not.toHaveBeenCalled();

    const step = layout.wheel(-200);
    expect(step.defaultPrevented).toBe(false);
    expect(layout.top()).toBe(100);
    expect(layout.rowTop("10.0")).toBe(252);
    expect(history.loadOlder).toHaveBeenCalledTimes(1);
    expect(history.loadOlder).toHaveBeenCalledWith("reader");
    // meiva:note
    // Scroll events before the in-flight flag reaches the view do not request a second page.
    layout.wheel(-10);
    expect(history.loadOlder).toHaveBeenCalledTimes(1);
    history.commit();
    expect(spinnerState()).toBe("loading");
    expect(runway().childElementCount).toBe(0);
    expect(viewportOfTimeline().querySelectorAll(".animate-spin, .animate-pulse")).toHaveLength(0);

    // meiva:note
    // A slow page: the reader scrolls on to the runway's top; the request in flight is not repeated.
    layout.wheel(-60);
    layout.wheel(-60);
    expect(layout.top()).toBe(0);
    expect(layout.rowTop("10.0")).toBe(352);
    expect(history.loadOlder).toHaveBeenCalledTimes(1);
  });

  it("lands the older page in the blank band without moving the loaded rows, and keeps paging on", () => {
    const layout = timelineLayout({ rowHeight: 300 });
    const items = [chat("10.0"), chat("11.0"), chat("12.0")];
    const history = paging(items);
    layout.scrollTo(100);
    history.commit();
    const reading = layout.rowTop("10.0");
    layout.writes.length = 0;

    history.land([chat("5.0"), chat("6.0"), ...items]);
    expect(layout.rowTop("10.0")).toBe(reading);
    expect(layout.top()).toBe(100 + 2 * 312);
    expect(layout.writes).toEqual([100 + 2 * 312]);
    expect(layout.rowTop("6.0") + 300 + 12).toBe(reading);
    expect(layout.rowTop("6.0")).toBeLessThan(0);
    expect(spinnerState()).toBe("idle");
    expect(runwayHeight()).toBe(300);

    // meiva:note
    // The reader scrolls on from the landed rows into the runway again: the next page is requested.
    layout.scrollTo(layout.top() - 400);
    expect(history.loadOlder).toHaveBeenCalledTimes(1);
    layout.scrollTo(250);
    expect(history.loadOlder).toHaveBeenCalledTimes(2);
    history.commit();
    const next = layout.rowTop("5.0");
    history.land([chat("1.0"), chat("5.0"), chat("6.0"), ...items], false);
    expect(layout.rowTop("5.0")).toBe(next);
    // meiva:note
    // The last page carried the reader past the runway: it closes in the same commit.
    expect(runwayHeight()).toBe(0);
    expect(layout.top()).toBe(250 + 312 - 300);
    layout.scrollTo(0);
    expect(layout.rowTop("1.0")).toBe(52);
    expect(history.loadOlder).toHaveBeenCalledTimes(2);
  });

  it("keeps the band the reader sees when a last short page lands, and closes it once it scrolls out of view", () => {
    const layout = timelineLayout();
    const items = Array.from({ length: 8 }, (_, index) => chat(`${10 + index}.0`));
    const history = paging(items);
    layout.scrollTo(0);
    history.commit();
    expect(layout.rowTop("10.0")).toBe(352);

    history.land([chat("1.0"), ...items], false);
    expect(layout.rowTop("10.0")).toBe(352);
    expect(layout.rowTop("1.0")).toBe(352 - 92);
    expect(runwayHeight()).toBe(300);
    expect(layout.top()).toBe(92);

    layout.scrollTo(320);
    const reading = layout.rowTop("10.0");
    expect(runwayHeight()).toBe(0);
    expect(layout.top()).toBe(20);
    expect(layout.rowTop("10.0")).toBe(reading);
    layout.scrollTo(0);
    expect(layout.rowTop("1.0")).toBe(52);
    expect(history.loadOlder).toHaveBeenCalledTimes(1);
  });

  it("closes an out-of-view runway when the history turns out to have no older page", () => {
    const layout = timelineLayout({ rowHeight: 300 });
    const items = [chat("10.0"), chat("11.0"), chat("12.0")];
    const history = paging(items);
    const tail = layout.top();
    history.land(items, false);
    expect(runwayHeight()).toBe(0);
    expect(layout.top()).toBe(tail - 300);
    expect(layout.top()).toBe(layout.naturalEnd());
  });

  it("does not request again after an empty or failed page until the reader scrolls", () => {
    const layout = timelineLayout({ rowHeight: 300 });
    const items = [chat("10.0"), chat("11.0"), chat("12.0")];
    const history = paging(items);
    layout.scrollTo(100);
    history.commit();
    history.land(items);
    history.commit();
    layout.resize();
    expect(layout.top()).toBe(100);
    expect(history.loadOlder).toHaveBeenCalledTimes(1);
    layout.scrollTo(90);
    expect(history.loadOlder).toHaveBeenCalledTimes(2);
  });

  it("retries from the runway's top with an upward wheel that can no longer scroll", () => {
    const layout = timelineLayout({ rowHeight: 300 });
    const items = [chat("10.0"), chat("11.0"), chat("12.0")];
    const history = paging(items);
    layout.scrollTo(0);
    history.commit();
    history.land(items);
    history.commit();
    expect(history.loadOlder).toHaveBeenCalledTimes(1);
    const step = layout.wheel(-100);
    expect(step.defaultPrevented).toBe(false);
    expect(layout.top()).toBe(0);
    expect(history.loadOlder).toHaveBeenCalledTimes(2);
  });

  // meiva:note
  // The writer does not hold a place under a dragged scrollbar thumb, so nothing may change above
  // the rows there: the drag asks for a page on release, and a closing runway waits for it.
  // meiva:link ui/web/src/docs/frontend-components/timeline-view/history-paging.md
  it("asks for a page when a scrollbar drag into the runway is released, not during it", () => {
    const layout = timelineLayout({ rowHeight: 300 });
    const history = paging([chat("10.0"), chat("11.0"), chat("12.0")]);
    const thumb = document.querySelector<HTMLElement>('[data-slot="scroll-area-scrollbar"]')!;
    act(() => { thumb.dispatchEvent(new PointerEvent("pointerdown", { button: 0, bubbles: true })); });
    layout.scrollTo(100);
    expect(history.loadOlder).not.toHaveBeenCalled();
    act(() => { window.dispatchEvent(new PointerEvent("pointerup", { button: 0 })); });
    expect(history.loadOlder).toHaveBeenCalledTimes(1);
    expect(layout.top()).toBe(100);
  });

  it("keeps a closing runway under a scrollbar drag and closes it, held, on release", () => {
    const layout = timelineLayout();
    const items = Array.from({ length: 8 }, (_, index) => chat(`${10 + index}.0`));
    const history = paging(items);
    layout.scrollTo(0);
    history.commit();
    const rows = [chat("1.0"), ...items];
    history.land(rows, false);
    expect(runwayHeight()).toBe(300);
    const thumb = document.querySelector<HTMLElement>('[data-slot="scroll-area-scrollbar"]')!;
    act(() => { thumb.dispatchEvent(new PointerEvent("pointerdown", { button: 0, bubbles: true })); });
    layout.scrollTo(400);
    const dragged = layout.rowTop("10.0");
    history.land([...rows, chat("20.0")], false);
    layout.resize();
    expect(runwayHeight()).toBe(300);
    expect(layout.rowTop("10.0")).toBe(dragged);
    act(() => { window.dispatchEvent(new PointerEvent("pointerup", { button: 0 })); });
    expect(runwayHeight()).toBe(0);
    expect(layout.rowTop("10.0")).toBe(dragged);
    expect(history.loadOlder).toHaveBeenCalledTimes(1);
  });
});

describe("load-older prepend keeps the reader's row", () => {
  beforeEach(() => {
    vi.useFakeTimers();
  });
  afterEach(() => {
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
    vi.useRealTimers();
  });

  function scrolledToTop(items: BackendTimelineItem[], layout: ReturnType<typeof timelineLayout>) {
    const history = paging(items);
    return {
      ...history,
      pullAtTop: () => {
        layout.scrollTo(0);
        expect(history.loadOlder).toHaveBeenCalledTimes(1);
        history.commit();
      },
    };
  }

  it("keeps the first visible row in place and lands the older rows in the band above it", () => {
    const layout = timelineLayout({ rowHeight: 300 });
    const items = [chat("10.0"), chat("11.0"), chat("12.0")];
    const history = scrolledToTop(items, layout);
    history.pullAtTop();
    const readingTop = layout.rowTop("10.0");
    history.land([chat("5.0"), chat("6.0"), ...items]);
    expect(layout.rowTop("10.0")).toBe(readingTop);
    expect(layout.top()).toBe(2 * 312);
    expect(layout.rowTop("6.0") + 312).toBe(readingTop);
  });

  it("uses four-part historical ids for the landing and the exact row lookup", () => {
    const layout = timelineLayout({ rowHeight: 320 });
    const recent = "s1.newer-boundary.1.0";
    const items = [chat(recent, "recent historical"), chat("1.0", "one"), chat("2.0", "two")];
    const history = scrolledToTop(items, layout);
    history.pullAtTop();
    const readingTop = layout.rowTop(recent);
    history.land([chat("s2.older-boundary.1.0", "older historical"), ...items]);
    expect(layout.rowTop(recent)).toBe(readingTop);
    expect(layout.top()).toBe(332);
  });

  it("never anchors on an ephemeral _marker row: the real row below it keeps its place", () => {
    const layout = timelineLayout({ rowHeight: 300 });
    const marker = makeItem({ item_id: "_marker.compact_done", kind: "system_note", source: "lifecycle", payload: "compact_done" });
    const items = [marker, chat("10.0", "ten"), chat("11.0", "eleven")];
    const history = scrolledToTop(items, layout);
    history.pullAtTop();
    const readingTop = layout.rowTop("10.0");
    // meiva:note
    // The marker is gone by the time the page lands; the reader's row is not.
    history.land([chat("5.0", "five"), chat("10.0", "ten"), chat("11.0", "eleven")]);
    expect(layout.viewport().querySelector("[data-timeline-column]")!.getAttribute("style")).toBeNull();
    expect(layout.rowTop("10.0")).toBe(readingTop);
  });

  it("does not scroll when only the pinned prompt is in view as the page lands", () => {
    const layout = timelineLayout({
      rowHeight: 300,
      height: (element) => (element.dataset.turnId === "0.0" ? 700 : undefined),
    });
    const items = [prompt, chat("10.0", "ten")];
    const history = scrolledToTop(items, layout);
    history.pullAtTop();
    expect(layout.rowTop("10.0")).toBeGreaterThan(600);
    history.land([prompt, chat("5.0", "five"), ...items.slice(1)]);
    expect(layout.top()).toBe(0);
  });

  // meiva:note
  // The system prompt, its standing head notes and re-attached compact summaries stay pinned at the
  // front of every loaded window, so older pages land below them. The reader's anchor skips these
  // heads, so a page landing at the top keeps the row being read in place.
  // meiva:link ui/web/src/docs/frontend-components/timeline-view/history-paging.md
  it.each([
    ["the system prompt", []],
    ["standing head notes", [
      { item_id: "1.0", kind: "system_note", source: "exec_timeout", payload: "t" },
      { item_id: "2.0", kind: "system_note", source: "memory", payload: "m" },
    ]],
    ["a re-attached compact summary", [
      { item_id: "s1.boundary.0.0", kind: "system_note", note_type: "compact_summary", note_harness: "meiva", payload: "sum" },
    ]],
  ] as const)("keeps the first real row in place when an older page lands under %s", (_label, notes) => {
    const head = [prompt, ...notes.map((note) => makeItem(note))];
    const layout = timelineLayout({ rowHeight: 300 });
    const items = [...head, chat("10.0", "ten"), chat("11.0", "eleven")];
    const history = scrolledToTop(items, layout);
    history.pullAtTop();
    const readingTop = layout.rowTop("10.0");
    history.land([...head, chat("5.0", "five"), ...items.slice(head.length)]);
    expect(layout.rowTop("10.0")).toBe(readingTop);
  });

  it("keeps the row the reader moved to while the page was in flight", () => {
    const layout = timelineLayout({ rowHeight: 300 });
    const items = [chat("10.0"), chat("11.0"), chat("12.0"), chat("13.0")];
    const history = scrolledToTop(items, layout);
    history.pullAtTop();
    layout.scrollTo(400);
    const readingTop = layout.rowTop("12.0");
    history.land([chat("5.0"), ...items]);
    expect(layout.rowTop("12.0")).toBe(readingTop);
    expect(layout.top()).toBe(400 + 312);
  });

  it("keeps the reading row through a prepend of rows with real, uneven heights", () => {
    const heights: Record<string, number> = { "5.0": 500, "6.0": 400, "7.0": 90, "8.0": 70, "9.0": 300 };
    const layout = timelineLayout({ rowHeight: (row) => heights[row.dataset.itemId ?? ""] ?? 80 });
    const items = [chat("7.0"), chat("8.0"), chat("9.0"), chat("10.0", "ten"), makeItem({ item_id: "11.0", kind: "assistant_message", payload: "x" })];
    heights["10.0"] = 400;
    heights["11.0"] = 400;
    const history = scrolledToTop(items, layout);
    history.pullAtTop();
    layout.scrollTo(200);
    const reading = layout.rowTop("9.0");
    history.land([chat("5.0"), chat("6.0"), ...items]);
    expect(layout.rowTop("9.0")).toBe(reading);
    expect(layout.top()).toBe(200 + 500 + 12 + 400 + 12);
  });
});
