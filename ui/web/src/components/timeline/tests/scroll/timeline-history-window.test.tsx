import { act, fireEvent, renderHook, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, onTestFinished, vi } from "vitest";

import { fakeBrowser } from "@/lib/browser/testing";
import type { BackendTimelineItem } from "@/lib/contracts/types";
import { cleanupTimelineTest, windowLimits, makeItem, renderTimeline as render, timelineLayout } from "../../view/timeline-test-mock";

import { TimelineView } from "../..";
import { findRowNode } from "../../anchor/dom";
import { useTimelineWindow } from "../../model/use-timeline-window";

afterEach(cleanupTimelineTest);

const chat = (n: number) => makeItem({ item_id: `${n}.0`, kind: "assistant_message", payload: `Reply ${n}` });
const chats = (from: number, to: number) => Array.from({ length: to - from + 1 }, (_, index) => chat(from + index));

// meiva:note
// A reader scrolls in steps no longer than the viewport (wheel, keys), so the window has mounted
// the rows under each new position before the next one.
// meiva:link ui/web/src/docs/frontend-components/timeline-view/bounded-window.md
function stepTo(layout: ReturnType<typeof timelineLayout>, target: number) {
  const step = 500;
  while (Math.abs(layout.top() - target) > step) {
    layout.scrollTo(layout.top() + (target > layout.top() ? step : -step));
  }
  layout.scrollTo(target);
}

const viewportOfTimeline = () => {
  const node = document.querySelector<HTMLElement>('[data-slot="scroll-area-viewport"]');
  if (!node) throw new Error("timeline viewport is not mounted");
  return node;
};

describe("deep history DOM window", () => {
  afterEach(() => {
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  // meiva:note
  // A reader parked in a long history (row n at 52 + (n-1)*92 in scroll space), with `count` rows
  // loaded: 90 at first, the rest streamed in below while they read.
  // meiva:link ui/web/src/docs/frontend-components/timeline-view/bounded-window.md
  function trackedHistory(count: number) {
    const layout = timelineLayout();
    const items = chats(1, count);
    const loadOlder = vi.fn();
    const view = (rows: BackendTimelineItem[], loadingOlder = false) => (
      <TimelineView items={rows} threadKey="tracked-bottom" hasMoreOlder loadingOlder={loadingOlder} onLoadOlder={loadOlder} />
    );
    const { rerender } = render(view(items.slice(0, 90)));
    layout.resize();
    stepTo(layout, 3000);
    rerender(view(items));
    expect(layout.top()).toBe(3000);
    // meiva:note
    // Away from the bottom the control is present and interactive; at the bottom
    // it is not rendered at all.
    // meiva:link ui/web/src/docs/frontend-components/timeline-view/sticky-scroll.md
    expect(screen.getByLabelText("Scroll down").className).not.toContain("opacity-0");
    if (count > 100) expect(layout.viewport().querySelector("[data-timeline-spacer]")).not.toBeNull();
    layout.writes.length = 0;
    return {
      layout, items, loadOlder,
      rerender: (rows: BackendTimelineItem[], loadingOlder = false) => rerender(view(rows, loadingOlder)),
      remount: (threadKey: string) => rerender(
        <TimelineView key={threadKey} items={items} threadKey={threadKey} hasMoreOlder onLoadOlder={loadOlder} />,
      ),
    };
  }

  it.each([90, 300])("lets the bottom button finish its smooth scroll with %i tracked rows", (count) => {
    const { layout } = trackedHistory(count);
    const end = layout.naturalEnd();
    fireEvent.click(screen.getByLabelText("Scroll down"));
    expect(layout.smoothTarget()).toBe(end);
    expect(layout.writes).toEqual([]);
    layout.finishSmooth();
    expect(layout.top()).toBe(layout.naturalEnd());
    expect(layout.top()).toBe(layout.max());
    expect(layout.viewport().querySelector(`.timeline-item[data-item-id="${count}.0"]`)).not.toBeNull();
    expect(screen.queryByLabelText("Scroll down")).toBeNull();
  });

  // meiva:note
  // Each agent mounts its own view (Home keys TimelineView by agent), so a switch is a fresh mount:
  // a first visit with no saved place opens on the tail.
  // meiva:link ui/web/src/docs/frontend-components/timeline-view/sticky-scroll.md
  it.each([90, 300])("opens a switched-to thread on the tail with %i tracked rows", (count) => {
    const { layout, remount } = trackedHistory(count);
    act(() => { remount("next-thread"); });
    expect(layout.top()).toBe(layout.naturalEnd());
    expect(layout.top()).toBe(layout.max());
    expect(layout.viewport().querySelector(`.timeline-item[data-item-id="${count}.0"]`)).not.toBeNull();
  });

  it("stays on the tail when an older page lands after the bottom button's ride", () => {
    const { layout, items, loadOlder, rerender } = trackedHistory(200);
    stepTo(layout, 0);
    expect(loadOlder).toHaveBeenCalledTimes(1);
    rerender(items, true);
    fireEvent.click(screen.getByLabelText("Scroll down"));
    layout.finishSmooth();
    expect(layout.top()).toBe(layout.naturalEnd());
    const older = Array.from({ length: 20 }, (_, index) => makeItem({
      item_id: `s1.older.${index + 1}.0`, kind: "assistant_message", payload: `Older ${index + 1}`,
    }));
    rerender([...older, ...items]);
    expect(layout.top()).toBe(layout.naturalEnd());
    expect(layout.viewport().querySelector('.timeline-item[data-item-id="200.0"]')).not.toBeNull();
  });

  it("windows expanded historical details through the outer timeline without an inner scrollport", () => {
    windowLimits.set("activationRows", 20);
    windowLimits.set("turnRows", 20);
    const reasoning = Array.from({ length: 60 }, (_, index) => makeItem({
      item_id: `${index + 1}.0`, kind: "reasoning", payload: `Thought ${index + 1}`,
    }));
    render(<TimelineView items={[...reasoning, makeItem({ item_id: "61.0", kind: "assistant_message", payload: "Done" })]} />);
    fireEvent.click(screen.getByTestId("turn-toggle"));
    const viewport = viewportOfTimeline();
    expect(screen.queryByTestId("turn-scroll-viewport")).toBeNull();
    expect(viewport.querySelectorAll("[data-virtual-row]").length).toBeLessThan(60);
    expect(viewport.querySelectorAll("[data-virtual-row]").length).toBeGreaterThan(0);
    expect(viewport.querySelector('[data-timeline-spacer="turn-before"]')).not.toBeNull();
    expect(screen.getByText("Done")).toBeTruthy();
  });

  it("mounts the pinned child at its own rank when compact ranks share an item ID", () => {
    const rows = Array.from({ length: 60 }, (_, i) => i === 0 ? "turn:0:shared"
      : i === 50 ? "turn:1:shared" : `turn:1:${i}.0`);
    const { result } = renderHook(() => useTimelineWindow({
      groups: [{ key: "turn", rank: 0, itemIds: ["shared"], memberRankKeys: ["0:shared", "1:shared"], estimatedHeight: 6000, expandedRows: rows }],
      enabled: true, turnRows: 20, measureRows: 10, identity: "ranked-history",
      viewportRef: { current: null }, contentRef: { current: null },
      isFollowing: () => false, pin: { itemId: "shared", rank: 1 }, tail: false,
    }));
    const range = result.current.rowRange(0);
    expect(range.start).toBe(38);
    expect(range.end).toBe(60);
  });

  it("keeps the clicked work header in place when it expands above a primary message", () => {
    windowLimits.set("measureRows", 5);
    const layout = timelineLayout({ rowHeight: 600 });
    const items = [
      ...Array.from({ length: 8 }, (_, index) => makeItem({
        item_id: `1.${index}`, kind: "reasoning", payload: `Step ${index + 1}`,
      })),
      makeItem({ item_id: "2.0", kind: "assistant_message", payload: "Final reply" }),
    ];
    render(<TimelineView items={items} threadKey="expand-keep-top" />);
    layout.scrollTo(40);
    expect(layout.top()).toBe(40);
    const headerTop = layout.rowTop("1.0");
    fireEvent.click(screen.getByTestId("turn-toggle"));
    expect(screen.getByTestId("turn-toggle").getAttribute("aria-expanded")).toBe("true");
    expect(layout.top()).toBe(40);
    expect(layout.rowTop("1.0")).toBe(headerTop);
    layout.resize();
    expect(layout.rowTop("1.0")).toBe(headerTop);
  });

  it("does not pin scrollTop to bottom when expanding a settled work block while following at the bottom", () => {
    const observers: ResizeObserverCallback[] = [];
    const prevResizeObserver = globalThis.ResizeObserver;
    onTestFinished(() => { globalThis.ResizeObserver = prevResizeObserver; });
    globalThis.ResizeObserver = class {
      constructor(cb: ResizeObserverCallback) { observers.push(cb); }
      observe = vi.fn();
      unobserve = vi.fn();
      disconnect = vi.fn();
      takeRecords() { return []; }
    };
    const items = [
      ...Array.from({ length: 12 }, (_, index) => makeItem({
        item_id: `1.${index}`, kind: "reasoning", payload: `Step ${index + 1}`,
      })),
      makeItem({ item_id: "2.0", kind: "assistant_message", payload: "Final reply" }),
    ];
    render(<TimelineView items={items} threadKey="expand-at-bottom-no-pin" />);
    const viewport = viewportOfTimeline();
    let scrollHeight = 1200;
    Object.defineProperty(viewport, "clientHeight", { value: 600, configurable: true });
    Object.defineProperty(viewport, "scrollHeight", { get: () => scrollHeight, configurable: true });
    act(() => {
      viewport.scrollTop = 600;
      fireEvent.scroll(viewport);
    });
    expect(viewport.scrollTop).toBe(600);

    fireEvent.click(screen.getByTestId("turn-toggle"));
    expect(screen.getByTestId("turn-toggle").getAttribute("aria-expanded")).toBe("true");
    scrollHeight = 2000;
    act(() => {
      for (const cb of observers) cb([], {} as ResizeObserver);
    });
    expect(viewport.scrollTop).toBe(600);
  });

  // meiva:note
  // An older page that lands while the reader is parked in history puts new rows above their row. The
  // window keeps the reader's row mounted (its pin follows the reader), so the writer holds it in place.
  // meiva:link ui/web/src/docs/frontend-components/timeline-view/history-paging.md
  it("keeps the reader's row and never jumps to the bottom when older history prepends after scrolling up", () => {
    windowLimits.set("activationRows", 20);
    windowLimits.set("measureRows", 5);
    const layout = timelineLayout();
    const allItems = chats(1, 60);
    const tailItems = allItems.slice(30);
    const { rerender } = render(
      <TimelineView items={tailItems} threadKey="scroll-up-prepend" hasMoreOlder loadingOlder={false} />,
    );
    layout.resize();
    stepTo(layout, 200);
    const screenTopBefore = layout.rowTop("32.0");
    rerender(<TimelineView items={tailItems} threadKey="scroll-up-prepend" hasMoreOlder loadingOlder />);
    rerender(<TimelineView items={allItems} threadKey="scroll-up-prepend" hasMoreOlder={false} loadingOlder={false} />);
    expect(layout.rowTop("32.0")).toBe(screenTopBefore);
    expect(layout.top()).toBeGreaterThan(200);
    expect(layout.top()).toBeLessThan(layout.naturalEnd() - 600);
    layout.resize();
    expect(layout.rowTop("32.0")).toBe(screenTopBefore);
  });

  it("keeps keyboard focus in the log when a focused card leaves the window", () => {
    const items = Array.from({ length: 1200 }, (_, index) => makeItem({
      item_id: `${index + 1}.0`, kind: "assistant_message", payload: `Reply ${index + 1}`,
    }));
    render(<TimelineView items={items} threadKey="focus-window" />);
    const viewport = viewportOfTimeline();
    const content = viewport.querySelector<HTMLElement>('[role="log"]')!;
    Object.defineProperty(viewport, "clientHeight", { value: 600, configurable: true });
    const prevRect = Object.getOwnPropertyDescriptor(HTMLElement.prototype, "getBoundingClientRect");
    onTestFinished(() => {
      if (prevRect) Object.defineProperty(HTMLElement.prototype, "getBoundingClientRect", prevRect);
      else Reflect.deleteProperty(HTMLElement.prototype, "getBoundingClientRect");
    });
    Object.defineProperty(HTMLElement.prototype, "getBoundingClientRect", {
      configurable: true,
      writable: true,
      value(this: HTMLElement) {
        if (this === viewport) return { top: 0, bottom: 600, height: 600 } as DOMRect;
        const group = this.matches("[data-virtual-group]") ? this : this.closest<HTMLElement>("[data-virtual-group]");
        const id = group?.querySelector<HTMLElement>(".timeline-item")?.dataset.itemId;
        const top = id ? 52 + (Number.parseInt(id) - 1) * 92 - viewport.scrollTop : 0;
        return { top, bottom: top + 80, height: 80 } as DOMRect;
      },
    });
    const button = viewport.querySelector<HTMLElement>('.timeline-item[data-item-id="1200.0"] button')!;
    button.focus();
    expect(document.activeElement).toBe(button);
    act(() => { viewport.scrollTop = 0; fireEvent.scroll(viewport); });
    expect(document.activeElement).toBe(content);
    vi.restoreAllMocks();
  });

  it("resolves a child row through its collapsed turn and rejects the same ID at another rank", () => {
    const viewport = document.createElement("div");
    const turn = document.createElement("div");
    turn.dataset.turnId = "3.0";
    turn.dataset.turnExpanded = "false";
    turn.dataset.turnMemberIds = "3.0 4.0";
    turn.dataset.turnMemberRanks = "0:3.0 0:4.0";
    turn.dataset.itemId = "3.0";
    turn.dataset.displayRank = "0";
    viewport.append(turn);
    expect(findRowNode(viewport, { itemId: "4.0", rank: 0 })).toEqual({ node: turn, collapsed: true });
    expect(findRowNode(viewport, { itemId: "3.0", rank: 0 })).toEqual({ node: turn, collapsed: true });
    expect(findRowNode(viewport, { itemId: "3.0", rank: 0, turn: true })).toEqual({ node: turn, collapsed: false });
    expect(findRowNode(viewport, { itemId: "4.0", rank: 1 })).toBeNull();
  });

  it("does not transfer an old thread's reading place onto identical IDs in a new thread", () => {
    const layout = timelineLayout();
    const items = chats(1, 300);
    const view = (threadKey: string) => (
      <TimelineView key={threadKey} items={items} threadKey={threadKey} scrollMemoryKey="entry:shared" />
    );
    const { rerender } = render(view("old-thread"));
    layout.resize();
    stepTo(layout, 20_000);
    const reading = layout.viewport().querySelector<HTMLElement>(".timeline-item")!;
    expect(reading).not.toBeNull();
    // meiva:note
    // Returning to the same thread lands on the saved row.
    act(() => { rerender(view("old-thread-away")); });
    act(() => { rerender(view("old-thread")); });
    expect(layout.top()).toBe(20_000);
    act(() => { rerender(view("new-thread")); });
    expect(layout.top()).toBe(layout.naturalEnd());
    expect(layout.top()).toBe(layout.max());
  });

  it("keeps the exact reading row while crossing 100 to 101 variable-height rows", () => {
    const layout = timelineLayout({ rowHeight: (row) => (Number.parseInt(row.dataset.itemId ?? "0") % 3 === 0 ? 260 : 60) });
    const items = chats(1, 101);
    const { rerender } = render(<TimelineView items={items.slice(0, 100)} threadKey="threshold" />);
    layout.resize();
    expect(layout.top()).toBe(layout.naturalEnd());
    stepTo(layout, layout.rowTop("51.0") + layout.top() - 100);
    const top = layout.rowTop("51.0");
    expect(top).toBe(100);
    rerender(<TimelineView items={items} threadKey="threshold" />);
    expect(layout.viewport().querySelector("[data-timeline-spacer]")).not.toBeNull();
    expect(layout.rowTop("51.0")).toBe(top);
    layout.resize();
    expect(layout.rowTop("51.0")).toBe(top);
    expect(layout.viewport().querySelectorAll(".timeline-item").length).toBeLessThan(80);
  });

  it("keeps the reader when a row above grows after layout", () => {
    let tallHeight = 80;
    const layout = timelineLayout({ rowHeight: (row) => (row.dataset.itemId === "50.0" ? tallHeight : 80) });
    render(<TimelineView items={chats(1, 300)} threadKey="large-row" />);
    layout.resize();
    stepTo(layout, 52 + 53 * 92 - 100);
    expect(layout.rowNode("50.0")).not.toBeNull();
    const top = layout.rowTop("54.0");
    tallHeight = 90_000;
    layout.resize();
    expect(layout.rowTop("54.0")).toBe(top);
    layout.resize();
    expect(layout.rowTop("54.0")).toBe(top);
    expect(layout.viewport().querySelectorAll(".timeline-item").length).toBeLessThan(80);
  });

  // meiva:note
  // Rows taller than the window's estimate: while the tail is followed the window measures its range
  // from the end, so pinning the natural end does not swap the mounted rows into a layout loop.
  // meiva:link ui/web/src/docs/frontend-components/timeline-view/bounded-window.md
  it("opens a long tail of rows taller than the window's estimate on the tail", () => {
    const layout = timelineLayout({ rowHeight: 160 });
    render(<TimelineView items={chats(1, 120)} threadKey="tall-tail" />);
    expect(layout.top()).toBe(layout.naturalEnd());
    layout.resize();
    expect(layout.top()).toBe(layout.naturalEnd());
  });

  // meiva:note
  // One jump, not a walk: the window under a position is what this pins, and walking 1200 rows in
  // viewport steps renders the timeline about 95 times, which outlasts the test timeout on a loaded
  // CI runner. Reading through history in steps is pinned by the tests around this one.
  it("mounts only the viewport and nearby rows while retaining the full scroll space", async () => {
    const layout = timelineLayout({ viewportHeight: 720 });
    render(<TimelineView items={chats(1, 1200)} threadKey="deep-history" />);
    layout.resize();
    layout.scrollTo(48_000);
    expect(layout.top()).toBe(48_000);
    await waitFor(() => {
      expect(layout.viewport().querySelectorAll(".timeline-item").length).toBeLessThan(60);
      expect(layout.viewport().querySelector('[data-timeline-spacer="before"]')).not.toBeNull();
      expect(layout.viewport().querySelector('[data-timeline-spacer="after"]')).not.toBeNull();
    });
  });

  // meiva:note
  // A reader scroll that lands where no row is mounted (scrollbar drag, Home, find-in-page into a
  // virtual spacer) leaves the anchor free: nothing is written until rows mount there.
  // meiva:link ui/web/src/docs/frontend-components/timeline-view/sticky-scroll.md
  it("keeps a jump into unmounted history where the reader put it", () => {
    const layout = timelineLayout({ viewportHeight: 720 });
    render(<TimelineView items={chats(1, 1200)} threadKey="deep-jump" />);
    layout.resize();
    layout.scrollTo(48_000);
    expect(layout.top()).toBe(48_000);
    expect(layout.viewport().querySelector('[data-timeline-spacer="after"]')).not.toBeNull();
  });

  // meiva:note
  // An expanded work block has no scrollport of its own: its rows are windowed
  // by the timeline's one window, so scrolling the timeline is what moves the
  // mounted rows inside a long run.
  // meiva:link ui/web/src/docs/frontend-components/timeline-view/deep-collapse.md
  it("windows the children of one long expanded work block through the timeline's own window", () => {
    const layout = timelineLayout({ viewportHeight: 360 });
    const items = Array.from({ length: 600 }, (_, index) => makeItem({
      item_id: `${index + 1}.0`,
      kind: "reasoning",
      payload: `Thought ${index + 1}`,
    }));
    render(<TimelineView items={items} threadKey="deep-run" />);
    layout.resize();
    fireEvent.click(screen.getByTestId("turn-toggle"));
    layout.resize();
    const viewport = layout.viewport();
    expect(screen.queryByTestId("turn-scroll-viewport")).toBeNull();
    expect(viewport.querySelectorAll('[data-turn-expanded="true"]').length).toBe(1);
    expect(viewport.querySelectorAll(".timeline-item").length).toBeLessThan(60);
    expect(viewport.querySelector('[data-timeline-spacer="turn-after"]')).not.toBeNull();
    stepTo(layout, 20_000);
    expect(viewport.querySelectorAll(".timeline-item").length).toBeLessThan(60);
    expect(viewport.querySelector('[data-timeline-spacer="turn-before"]')).not.toBeNull();
    expect(viewport.querySelector('[data-timeline-spacer="turn-after"]')).not.toBeNull();
  });

  it("does not jump the window or scrollTop backward when smooth scrolling overlaps live commits in a virtualized expanded turn", () => {
    const layout = timelineLayout({ viewportHeight: 600, rowHeight: 300 });
    const work = Array.from({ length: 260 }, (_, index) => makeItem({
      item_id: `1.${index}`,
      kind: "reasoning",
      payload: `Thought ${index + 1}`,
    }));
    const { rerender } = render(<TimelineView items={work} threadKey="smooth-drift-jump" turnActive />);
    layout.resize();
    fireEvent.click(screen.getByTestId("turn-toggle"));
    layout.resize();

    stepTo(layout, 500);
    for (let step = 1; step <= 8; step += 1) {
      const next = layout.top() + 300;
      layout.drift(next);
      rerender(
        <TimelineView
          items={[...work, makeItem({ item_id: `1.${260 + step}`, kind: "reasoning", payload: `Live ${step}` })]}
          threadKey="smooth-drift-jump"
          turnActive
        />,
      );
      layout.echo();
      expect(layout.top()).toBeGreaterThanOrEqual(next);
      const visible = [...layout.viewport().querySelectorAll<HTMLElement>(".timeline-item")].some((node) => {
        const rect = node.getBoundingClientRect();
        return rect.bottom > 44 && rect.top < 600;
      });
      expect(visible).toBe(true);
    }
  });

  it("mounts rows at the dragged position and does not snap back during scrollbar drag from tail or history", () => {
    const layout = timelineLayout({ viewportHeight: 600, rowHeight: 300 });
    const items = chats(1, 200);
    render(<TimelineView items={items} threadKey="scrollbar-drag-window" />);
    layout.resize();
    const thumb = document.querySelector<HTMLElement>('[data-slot="scroll-area-scrollbar"]')!;
    const hasVisibleRow = () => [...layout.viewport().querySelectorAll<HTMLElement>(".timeline-item")].some((node) => {
      const rect = node.getBoundingClientRect();
      return rect.bottom > 44 && rect.top < 600;
    });

    act(() => { thumb.dispatchEvent(new PointerEvent("pointerdown", { button: 0, bubbles: true })); });
    layout.scrollTo(layout.top() - 5000);
    expect(hasVisibleRow()).toBe(true);
    const draggedTop = layout.top();
    act(() => { window.dispatchEvent(new PointerEvent("pointerup", { button: 0 })); });
    expect(layout.top()).toBe(draggedTop);

    act(() => { thumb.dispatchEvent(new PointerEvent("pointerdown", { button: 0, bubbles: true })); });
    layout.scrollTo(5_000);
    expect(hasVisibleRow()).toBe(true);
    act(() => { window.dispatchEvent(new PointerEvent("pointerup", { button: 0 })); });
    expect(layout.top()).toBe(5_000);
    expect(hasVisibleRow()).toBe(true);
  });

  it("does not jump scrollTop backward when scrolling down near the tail of tall virtualized rows during live updates", () => {
    const layout = timelineLayout({ viewportHeight: 600, rowHeight: 300 });
    const items = chats(1, 200);
    const { rerender } = render(<TimelineView items={items} threadKey="tall-tail-drift" />);
    layout.resize();

    stepTo(layout, 12_000);
    for (let step = 1; step <= 8; step += 1) {
      const next = layout.top() + 300;
      layout.drift(next);
      rerender(<TimelineView items={[...items, chat(200 + step)]} threadKey="tall-tail-drift" />);
      layout.echo();
      expect(layout.top()).toBeGreaterThanOrEqual(next);
      const visible = [...layout.viewport().querySelectorAll<HTMLElement>(".timeline-item")].some((node) => {
        const rect = node.getBoundingClientRect();
        return rect.bottom > 44 && rect.top < 600;
      });
      expect(visible).toBe(true);
    }
  });
});


it("restores expanded work and detail blocks when returning to an agent, and after a reload", () => {
  const work = [makeItem({ item_id: "1.0", kind: "reasoning", payload: "Read this detail" })];
  const browser = fakeBrowser({ session: {} });
  const view = (agent: string, items: BackendTimelineItem[]) => (
    <TimelineView key={agent} threadKey={agent} items={items} reloadRestore={{ state: "enabled", session: browser.session, now: () => 1000 }} />
  );
  const expectExpanded = () => {
    expect(screen.getByTestId("turn-toggle").getAttribute("aria-expanded")).toBe("true");
    expect(screen.getByTestId("card-toggle").getAttribute("aria-expanded")).toBe("true");
    expect(screen.getByText("Read this detail")).toBeTruthy();
  };
  const { rerender, unmount } = render(view("A", work));
  fireEvent.click(screen.getByTestId("turn-toggle"));
  fireEvent.click(screen.getByTestId("card-toggle"));
  expectExpanded();
  rerender(view("B", work));
  expect(screen.getByTestId("turn-toggle").getAttribute("aria-expanded")).toBe("false");
  rerender(view("A", work));
  expectExpanded();

  unmount();
  render(view("A", work));
  expectExpanded();
});
