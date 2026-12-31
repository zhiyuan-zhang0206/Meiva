import { act, render } from "@testing-library/react";
import { useLayoutEffect, useRef } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { POINTER_STICKY_THRESHOLDS, TOUCH_STICKY_THRESHOLDS, type StickyThresholds } from "@/lib/layout/sticky";

import { timelineLayout } from "../../view/timeline-test-mock";
import { TAIL, type ViewAnchor } from "../../anchor/dom";
import { useViewportAnchor, type AnchorChangeCause, type ViewportAnchor } from "../../anchor/use-viewport-anchor";

// meiva:note
// The writer alone, over a bare log: rows are 100px (12px apart, the log padded 52/24), the
// viewport 600px and the mouse bottom zone 30px. Twenty rows put row n at 52 + (n-1)*112 in scroll
// space and the natural end at 1704.
// meiva:link ui/web/src/docs/frontend-components/timeline-view/sticky-scroll.md

const ids = (from: number, to: number) => Array.from({ length: to - from + 1 }, (_, i) => String(from + i));
const rowAt = (itemId: string, offset: number): Extract<ViewAnchor, { kind: "row" }> => ({ kind: "row", row: { itemId, rank: 0 }, offset });

function harness(
  initial: string[],
  heights: Record<string, number> = {},
  options: {
    thresholds?: StickyThresholds;
    viewportHeight?: number;
    devicePixelRatio?: number;
    overlay?: number;
    onReaderInRunway?: () => void;
  } = {},
) {
  const thresholds = options.thresholds ?? POINTER_STICKY_THRESHOLDS;
  const layout = timelineLayout({
    viewportHeight: options.viewportHeight,
    devicePixelRatio: options.devicePixelRatio,
    rowHeight: (row) => heights[row.dataset.itemId ?? ""] ?? 100,
  });
  const changes: { anchor: ViewAnchor; cause: AnchorChangeCause }[] = [];
  const onChange = (anchor: ViewAnchor, cause: AnchorChangeCause) => changes.push({ anchor, cause });
  let controls: ViewportAnchor | null = null;
  let atEnd = true;
  function Harness({ rows }: { rows: string[] }) {
    const wrapperRef = useRef<HTMLDivElement>(null);
    const viewportRef = useRef<HTMLDivElement>(null);
    const contentRef = useRef<HTMLDivElement>(null);
    const overlaySlackRef = useRef<HTMLDivElement>(null);
    const runwayRef = useRef<HTMLDivElement>(null);
    const result = useViewportAnchor({
      wrapperRef, viewportRef, contentRef, overlaySlackRef, runwayRef, thresholds,
      olderAbove: options.onReaderInRunway !== undefined, onReaderInRunway: options.onReaderInRunway,
      overlayHeight: options.overlay,
      onChange, onUnresolved: () => undefined,
    });
    const anchor = result.controls;
    atEnd = result.atEnd;
    controls = anchor;
    // meiva:note
    // The view applies the anchor after every commit, as TimelineView does once placement has run.
    useLayoutEffect(() => { anchor.apply(); });
    return (
      <div ref={wrapperRef}>
        <div data-slot="scroll-area-scrollbar"><div data-testid="scrollbar-thumb" /></div>
        <div ref={viewportRef} data-testid="scroll-viewport" data-slot="scroll-area-viewport">
          <div data-timeline-column>
            <div ref={runwayRef} data-timeline-runway />
            <div ref={contentRef} role="log" className="space-y-3">
              {rows.map((id) => (
                <div key={id} className="timeline-item" data-item-id={id} data-display-rank="0" />
              ))}
            </div>
            <div ref={overlaySlackRef} data-timeline-overlay-slack />
          </div>
        </div>
      </div>
    );
  }
  const view = render(<Harness rows={initial} />);
  return {
    ...layout,
    thumb: view.getByTestId("scrollbar-thumb"),
    changes,
    atEnd: () => atEnd,
    rows: (rows: string[]) => view.rerender(<Harness rows={rows} />),
    place: (anchor: ViewAnchor) => act(() => controls!.place(anchor)),
    current: () => controls!.current(),
    heights,
  };
}

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe.each(["tail", "bounded-tail"] as const)(
  "closing the Android keyboard while holding %s",
  (kind) => {
    const anchor: ViewAnchor = kind === "tail"
      ? TAIL
      : { kind, row: { itemId: "20", rank: 0 } };
    it.each(["scroll", "resize"])("keeps the last row clear of the dock when %s arrives first", (firstEvent) => {
      const dockOverlap = 43;
      const onReaderInRunway = vi.fn();
      const view = harness(ids(1, 20), { "20": 100.7 }, {
        thresholds: TOUCH_STICKY_THRESHOLDS,
        viewportHeight: 400.3,
        devicePixelRatio: 2.625,
        overlay: dockOverlap,
        onReaderInRunway,
      });
      view.place(anchor);
      const runway = view.viewport().querySelector("[data-timeline-runway]");
      expect(runway?.getBoundingClientRect().height).toBe(200);
      expect(view.atEnd()).toBe(true);
      const clampDeltas: number[] = [];

      for (const height of [448.3, 508.3, 608.3, 748.3]) {
        view.setViewportHeight(height);
        const viewport = view.viewport();
        clampDeltas.push(view.top() - (viewport.scrollHeight - viewport.clientHeight));
        if (firstEvent === "scroll") view.echo();
        view.resize();
        if (firstEvent === "resize") view.echo();

        expect(runway?.getBoundingClientRect().height).toBe(Math.ceil(viewport.clientHeight / 2));
        expect(view.current()).toEqual(anchor);
        expect(view.atEnd()).toBe(true);
        expect(view.rowNode("20")!.getBoundingClientRect().bottom)
          .toBeLessThan(viewport.getBoundingClientRect().bottom - dockOverlap);
        expect(Math.abs(view.naturalEnd() - view.top())).toBeLessThanOrEqual(1);
      }

      expect(clampDeltas.some((delta) => Math.abs(delta) >= 0.5 && !Number.isInteger(delta))).toBe(true);
      expect(onReaderInRunway).not.toHaveBeenCalled();

      // A real scroll during the next resize is taken over by the reader.
      const readerTop = view.top() - 280;
      view.setViewportHeight(760.3);
      view.drift(readerTop);
      view.resize();
      view.echo();
      expect(view.current()?.kind).toBe("row");
      expect(view.atEnd()).toBe(false);
    });
  },
);

it("holds the tail when the browser clamp differs from the reported end by more than one CSS pixel", () => {
  const dockOverlap = 43;
  const view = harness(ids(1, 7), { "7": 89.5 }, {
    viewportHeight: 240,
    devicePixelRatio: 2.625,
    overlay: dockOverlap,
    onReaderInRunway: vi.fn(),
  });
  view.place(TAIL);

  // With the original runway, the 1000.5px scroll content rounds up and the 350.49px
  // viewport rounds down. The browser clamps to the device-pixel-aligned range.
  view.setViewportHeight(350.49);
  const viewport = view.viewport();
  expect(viewport.scrollHeight).toBe(1001);
  expect(viewport.clientHeight).toBe(350);
  expect(651 - view.top()).toBeCloseTo(1.09524, 4);

  view.resize();
  view.echo();

  expect(view.current()).toEqual(TAIL);
  expect(view.atEnd()).toBe(true);
  expect(view.rowNode("7")!.getBoundingClientRect().bottom)
    .toBeLessThan(viewport.getBoundingClientRect().bottom - dockOverlap);
});

describe("the viewport anchor writer", () => {
  it("pins the tail to the natural end as content grows, from rows or from heights", () => {
    const view = harness(ids(1, 20));
    view.place(TAIL);
    expect(view.top()).toBe(1704);

    view.rows(ids(1, 22));
    expect(view.top()).toBe(1704 + 2 * 112);
    expect(view.top()).toBe(view.naturalEnd());

    view.heights["21"] = 400;
    view.resize();
    expect(view.top()).toBe(1704 + 2 * 112 + 300);
    expect(view.top()).toBe(view.naturalEnd());
  });

  it("keeps the anchor row at its offset when content above it grows", () => {
    const view = harness(ids(3, 20));
    view.place(rowAt("10", 100));
    expect(view.rowTop("10")).toBe(100);

    view.rows(ids(1, 20));
    expect(view.rowTop("10")).toBe(100);

    view.heights["4"] = 350;
    view.resize();
    expect(view.rowTop("10")).toBe(100);

    view.rows(ids(1, 25));
    expect(view.rowTop("10")).toBe(100);
  });

  it("reads a scroll it did not write back from the DOM as the reader's new place", () => {
    const view = harness(ids(1, 20));
    view.place(rowAt("10", 100));
    view.scrollTo(500);
    // meiva:note
    // Row 5 is the first whose bottom clears the 44px header bar: its top sits at 52 + 448 - 500.
    expect(view.changes.at(-1)).toEqual({ anchor: rowAt("5", 0), cause: "reader" });

    view.heights["7"] = 300;
    view.resize();
    expect(view.rowTop("5")).toBe(0);
    expect(view.rowTop("10")).toBe(560 + 200);
  });

  it("ignores the scroll event that echoes its own write", () => {
    const view = harness(ids(1, 20));
    // meiva:note
    // Row 16 at 38 puts the viewport 10px above the natural end: inside the bottom zone, where a
    // reader's own scroll would read back as the tail.
    view.place(rowAt("16", 38));
    expect(view.top()).toBe(1694);
    view.echo();
    expect(view.changes.filter(({ cause }) => cause === "reader")).toEqual([]);

    view.rows(ids(1, 24));
    expect(view.top()).toBe(1694);
    expect(view.rowTop("16")).toBe(38);
  });

  it("keeps a reader's movement that has no scroll event yet, and still compensates rows above", () => {
    const view = harness(ids(3, 20));
    view.place(rowAt("10", 100));
    const placed = view.top();

    view.drift(placed - 160);
    view.rows(ids(3, 21));
    expect(view.top()).toBe(placed - 160);
    expect(view.rowTop("10")).toBe(260);

    view.rows(ids(1, 21));
    expect(view.top()).toBe(placed - 160 + 2 * 112);
    expect(view.rowTop("10")).toBe(260);

    view.drift(view.top() + 50);
    view.rows(ids(0, 21));
    expect(view.rowTop("10")).toBe(210);
  });

  it("derives the reader's new anchor row when apply() runs on drift before the scroll event arrives", () => {
    const view = harness(ids(1, 20));
    view.place(rowAt("3", 100));
    const placed = view.top();
    view.changes.length = 0;

    view.drift(placed + 600);
    view.rows(ids(1, 21));
    view.echo();

    expect(view.top()).toBe(placed + 600);
    const current = view.current();
    expect(current?.kind).toBe("row");
    if (current?.kind === "row") expect(current.row.itemId).not.toBe("3");
    const lastChange = view.changes.at(-1);
    expect(lastChange?.cause).toBe("reader");
    expect(lastChange?.anchor.kind).toBe("row");
  });

  it("does not yank a gentle upward scroll from the tail back down when apply() runs before onScroll", () => {
    const view = harness(ids(1, 20));
    view.place(TAIL);
    const end = view.naturalEnd();

    act(() => { view.viewport().dispatchEvent(new WheelEvent("wheel", { deltaY: -2, bubbles: true })); });
    view.drift(end - 40);
    view.rows(ids(1, 21));
    view.echo();

    expect(view.top()).toBe(end - 40);
    expect(view.current()?.kind).toBe("row");
  });

  it.each(["row", "tail"])("lets a held scrollbar own the viewport until it lands on the %s", (landing) => {
    const view = harness(ids(1, 20));
    view.place(TAIL);
    act(() => { view.thumb.dispatchEvent(new PointerEvent("pointerdown", { button: 0, bubbles: true })); });
    view.writes.length = 0;

    view.scrollTo(500);
    view.heights["1"] = 200;
    view.resize();
    expect(view.top()).toBe(500);
    expect(view.writes).toEqual([]);
    expect(view.current()).toEqual(TAIL);

    view.scrollTo(landing === "tail" ? view.naturalEnd() : 600);
    act(() => { window.dispatchEvent(new PointerEvent("pointerup", { button: 0 })); });
    expect(view.current()).toEqual(landing === "tail" ? TAIL : rowAt("5", 0));
    view.heights["1"] = 300;
    view.resize();
    expect(view.top()).toBe(landing === "tail" ? view.naturalEnd() : 700);
  });

  it("leaves the tail on an upward wheel notch before its scroll event arrives", () => {
    const view = harness(ids(1, 20));
    view.place(TAIL);
    act(() => { view.viewport().dispatchEvent(new WheelEvent("wheel", { deltaY: 8, bubbles: true })); });
    view.rows(ids(1, 21));
    expect(view.top()).toBe(view.naturalEnd());

    act(() => { view.viewport().dispatchEvent(new WheelEvent("wheel", { deltaY: -8, bubbles: true })); });
    expect(view.changes.at(-1)?.cause).toBe("reader");
    expect(view.current()?.kind).toBe("row");
    const left = view.top();
    view.rows(ids(1, 23));
    expect(view.top()).toBe(left);
  });

  it("preserves every 4px manual step from 80px away and follows again at the actual end", () => {
    const view = harness(ids(1, 20));
    view.place(TAIL);
    const end = view.naturalEnd();
    view.scrollTo(end - 80);

    for (let distance = 76; distance >= 0; distance -= 4) {
      const before = view.top();
      view.scrollTo(end - distance);
      view.resize();
      expect(view.top() - before).toBe(4);
      expect(view.current()?.kind).toBe(distance === 0 ? "tail" : "row");
    }

    view.rows(ids(1, 23));
    expect(view.top()).toBe(view.naturalEnd());
  });

  it("keeps a follower following on sub-pixel resting jitter, and leaves on any upward scroll away from the end", () => {
    const view = harness(ids(1, 20));
    view.place(TAIL);
    act(() => { view.viewport().dispatchEvent(new WheelEvent("wheel", { deltaY: -1, bubbles: true })); });
    view.scrollTo(view.naturalEnd() - 1);
    expect(view.current()).toEqual(TAIL);
    view.rows(ids(1, 21));
    expect(view.top()).toBe(view.naturalEnd());

    const away = view.naturalEnd() - 5;
    view.scrollTo(away);
    expect(view.current()?.kind).toBe("row");
    view.rows(ids(1, 22));
    expect(view.top()).toBe(away);
  });

  it.each([3, 20])("mobile touch scroll-up of %ipx inside the wide touch bottom zone never snaps back to tail", (delta) => {
    const view = harness(ids(1, 20), {}, { thresholds: TOUCH_STICKY_THRESHOLDS, viewportHeight: 770 });
    view.place(TAIL);
    const tail = view.naturalEnd();
    expect(view.top()).toBe(tail);

    view.touchStart(500);
    view.touchMove(500 + delta);
    expect(view.current()?.kind).toBe("row");
    view.scrollTo(tail - delta);
    view.touchEnd();
    expect(view.current()?.kind).toBe("row");
    expect(view.top()).toBe(tail - delta);

    view.writes.length = 0;
    view.rows(ids(1, 22));
    view.heights["22"] = 300;
    view.resize();
    expect(view.current()?.kind).toBe("row");
    expect(view.top()).toBe(tail - delta);
    expect(view.writes).toEqual([]);
  });

  it("releases tail on touchmove upward drag before scroll arrives, ignoring horizontal swipes and 1px taps", () => {
    const view = harness(ids(1, 20), {}, { thresholds: TOUCH_STICKY_THRESHOLDS, viewportHeight: 770 });
    view.place(TAIL);

    view.touchStart(500, 100);
    view.touchMove(501, 100);
    view.touchEnd();
    expect(view.current()).toEqual(TAIL);

    view.touchStart(500, 100);
    view.touchMove(504, 140);
    view.touchEnd();
    expect(view.current()).toEqual(TAIL);

    view.touchStart(500, 100);
    view.touchMove(503, 100);
    expect(view.current()?.kind).toBe("row");
    const left = view.top();
    view.rows(ids(1, 22));
    expect(view.top()).toBe(left);
    view.scrollTo(left - 6);
    view.touchEnd();
    expect(view.current()?.kind).toBe("row");
    expect(view.top()).toBe(left - 6);
  });

  it("does not re-stick to tail during sub-pixel upward deceleration or a tiny thumb-lift roll on touch", () => {
    const view = harness(ids(1, 20), {}, { thresholds: TOUCH_STICKY_THRESHOLDS, viewportHeight: 770 });
    view.place(TAIL);
    const tail = view.naturalEnd();

    view.touchStart(500);
    view.touchMove(510);
    for (let step = 1; step <= 18; step += 1) {
      view.scrollTo(tail - step * 0.4);
    }
    const liftedAt = tail - 18 * 0.4 + 2;
    view.scrollTo(liftedAt);
    view.touchEnd();
    expect(view.current()?.kind).toBe("row");

    view.scrollTo(liftedAt - 2);
    view.scrollTo(liftedAt - 2.4);
    view.scrollTo(liftedAt - 2.7);
    expect(view.current()?.kind).toBe("row");
    const settled = view.top();
    view.rows(ids(1, 22));
    view.resize();
    expect(view.top()).toBe(settled);
  });

  it("follows on mobile only after the touch reaches the natural end", () => {
    const view = harness(ids(1, 20), {}, { thresholds: TOUCH_STICKY_THRESHOLDS, viewportHeight: 770 });
    view.place(TAIL);
    const tail = view.naturalEnd();

    view.touchStart(500);
    view.touchMove(510);
    view.scrollTo(tail - 10);
    view.touchEnd();
    expect(view.current()?.kind).toBe("row");

    view.scrollTo(tail - 300);
    view.touchStart(300);
    view.touchMove(120);
    view.scrollTo(tail - 100);
    view.touchEnd();
    expect(view.current()?.kind).toBe("row");
    view.touchStart(300);
    view.touchMove(120);
    view.scrollTo(tail);
    view.touchEnd();
    expect(view.current()).toEqual(TAIL);
    view.rows(ids(1, 22));
    expect(view.top()).toBe(view.naturalEnd());
  });

  it("keeps upward touch direction when older rows prepend mid-drag inside the touch bottom zone", () => {
    const view = harness(ids(10, 30), {}, { thresholds: TOUCH_STICKY_THRESHOLDS, viewportHeight: 770 });
    view.place(TAIL);
    const tail = view.naturalEnd();

    view.touchStart(500);
    view.touchMove(512);
    view.scrollTo(tail - 12);
    const row = view.rowTop("24");
    view.rows([...ids(1, 9), ...ids(10, 30)]);
    expect(view.rowTop("24")).toBe(row);
    view.touchEnd();
    expect(view.current()?.kind).toBe("row");
    expect(view.rowTop("24")).toBe(row);
  });

  it("keeps the row under a held finger in place when older rows land above it", () => {
    const view = harness(ids(10, 30));
    view.place(TAIL);
    view.scrollTo(1000);
    view.touchStart();
    view.scrollTo(900);
    const row = view.rowTop("15");
    view.rows([...ids(1, 9), ...ids(10, 30)]);
    expect(view.rowTop("15")).toBe(row);
    view.touchEnd();
    expect(view.rowTop("15")).toBe(row);
  });

  it("does nothing while a touch is held, and reads the place where the finger lifts", () => {
    const view = harness(ids(1, 20));
    view.place(TAIL);
    view.touchStart();
    view.rows(ids(1, 21));
    expect(view.top()).toBe(1704);
    view.scrollTo(1500);
    view.rows(ids(1, 22));
    expect(view.top()).toBe(1500);
    view.touchEnd();
    expect(view.current()?.kind).toBe("row");
    view.rows(ids(1, 23));
    expect(view.top()).toBe(1500);
  });

  it("turns a collapse placement within a pixel of the natural end into a tail anchor", () => {
    const view = harness(ids(1, 20));
    view.place({ ...rowAt("20", 477), clampToTail: true });
    expect(view.current()).toEqual(TAIL);
    expect(view.top()).toBe(view.naturalEnd());

    view.rows(ids(1, 21));
    expect(view.top()).toBe(view.naturalEnd());
  });

  it("consumes the collapse placement before a later viewport resize clamps the row", () => {
    const view = harness(ids(1, 20));
    const row = rowAt("12", 44);
    view.place({ ...row, clampToTail: true });
    expect(view.current()).toEqual(row);
    expect(view.rowTop("12")).toBe(44);

    view.setViewportHeight(1200);
    view.resize();
    expect(view.top()).toBe(view.naturalEnd());
    expect(view.current()).toEqual(row);

    view.rows(ids(1, 22));
    expect(view.rowTop("12")).toBe(44);
    expect(view.top()).toBeLessThan(view.naturalEnd());
  });
});
