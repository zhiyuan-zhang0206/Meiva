import { act, render } from "@testing-library/react";
import { useLayoutEffect, useRef } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { POINTER_STICKY_THRESHOLDS, TOUCH_STICKY_THRESHOLDS, type StickyThresholds } from "@/lib/layout/sticky";

import { timelineLayout } from "../view/timeline-test-mock";
import { TAIL, type ViewAnchor } from "./dom";
import { useViewportAnchor, type AnchorChangeCause, type ViewportAnchor } from "./use-viewport-anchor";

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
  options: { thresholds?: StickyThresholds; viewportHeight?: number; overlay?: number; sendId?: string; measureOverlay?: () => number } = {},
) {
  const thresholds = options.thresholds ?? POINTER_STICKY_THRESHOLDS;
  const layout = timelineLayout({
    viewportHeight: options.viewportHeight,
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
    const sendReserveRef = useRef<HTMLDivElement>(null);
    const result = useViewportAnchor({
      wrapperRef, viewportRef, contentRef, overlaySlackRef, sendReserveRef, thresholds,
      onChange, onUnresolved: () => undefined, measureBottomOverlayHeight: options.measureOverlay,
    });
    const anchor = result.controls;
    atEnd = result.atEnd;
    controls = anchor;
    // meiva:note
    // The view applies the anchor after every commit, as TimelineView does once placement has run.
    useLayoutEffect(() => { anchor.apply(); });
    return (
      <div ref={wrapperRef}>
        <div ref={viewportRef} data-testid="scroll-viewport" data-slot="scroll-area-viewport">
          <div data-timeline-column>
            <div ref={contentRef} role="log" className="space-y-3">
              {rows.map((id) => (
                <div key={id} className="timeline-item" data-item-id={id} data-display-rank="0"
                  data-local-send-id={id === options.sendId || id === "confirmed" ? options.sendId : undefined} />
              ))}
            </div>
            <div ref={overlaySlackRef} data-timeline-overlay-slack style={{ height: options.overlay ?? 0 }} />
            <div ref={sendReserveRef} data-timeline-spacer="send" />
          </div>
        </div>
      </div>
    );
  }
  const view = render(<Harness rows={initial} />);
  return {
    ...layout,
    changes,
    atEnd: () => atEnd,
    rows: (rows: string[]) => view.rerender(<Harness rows={rows} />),
    place: (anchor: ViewAnchor) => act(() => controls!.place(anchor)),
    send: (id: string) => act(() => { controls!.placeLocalSend(id); }),
    current: () => controls!.current(),
    heights,
  };
}

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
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

  it.each([3, 5, 10, 20])("mobile touch scroll-up of %ipx inside the wide touch bottom zone never snaps back to tail", (delta) => {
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

describe("a local send", () => {
  it("places the bubble once and holds the reply start while content consumes the reserve", () => {
    const view = harness(ids(1, 20), {}, { sendId: "21" });
    view.place(TAIL);
    view.rows(ids(1, 21));
    view.send("21");

    expect(view.rowNode("21")!.getBoundingClientRect().bottom).toBeCloseTo(414.67, 0);
    const parked = view.top();
    expect(view.max() - parked).toBeLessThan(1);
    expect(view.atEnd()).toBe(true);

    view.writes.length = 0;
    view.rows([...ids(1, 20), "confirmed", "22"]);
    const firstReplyTop = view.rowTop("22");
    expect(view.top()).toBeCloseTo(parked, 0);

    view.heights["22"] = 1100;
    view.resize();
    expect(view.rowTop("22")).toBeCloseTo(firstReplyTop, 0);
    expect(view.atEnd()).toBe(false);
    expect(view.writes).toEqual([]);

    view.place(TAIL);
    expect(view.top()).toBe(view.naturalEnd());
  });

  it("keeps a short first send at the natural top after a short reply", () => {
    const view = harness(["1"], {}, { sendId: "1" });
    view.place(TAIL);
    view.send("1");
    expect(view.top()).toBe(0);
    expect(view.max()).toBe(0);

    view.rows(["1", "2"]);
    expect(view.top()).toBe(0);
    expect(view.rowTop("1")).toBe(52);
    expect(view.atEnd()).toBe(true);
  });

  it("clears a grown dock and a smaller keyboard viewport and keeps the end of a tall bubble visible", () => {
    const view = harness(ids(1, 21), { "21": 900 }, { sendId: "21", overlay: 90, viewportHeight: 430 });
    view.place(TAIL);
    view.send("21");
    expect(view.rowNode("21")!.getBoundingClientRect().bottom).toBeCloseTo(241.33, 0);

    view.heights["21"] = 1200;
    view.resize();
    expect(view.rowNode("21")!.getBoundingClientRect().bottom).toBeCloseTo(241.33, 0);
    view.setViewportHeight(340);
    view.resize();
    expect(view.rowNode("21")!.getBoundingClientRect().bottom).toBeCloseTo(181.33, 0);
  });

  it("uses the live dock even when the scroll slack still matches the previous dock height", () => {
    const view = harness(ids(1, 21), {}, { sendId: "21", overlay: 90, measureOverlay: () => 0 });
    view.place(TAIL);
    view.send("21");
    expect(view.rowNode("21")!.getBoundingClientRect().bottom).toBeCloseTo(414.67, 0);
  });

  it.each(["wheel", "key", "touch"])("releases the sent bubble on %s intent before its scroll event", (gesture) => {
    const view = harness(ids(1, 21), {}, { sendId: "21" });
    view.place(TAIL);
    view.send("21");
    const parked = view.top();
    act(() => {
      if (gesture === "wheel") view.viewport().dispatchEvent(new WheelEvent("wheel", { deltaY: -8 }));
      if (gesture === "key") view.viewport().dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowUp" }));
    });
    if (gesture === "touch") view.touchStart(250);

    view.heights["21"] = 180;
    view.resize();
    expect(view.top()).toBeCloseTo(parked, 0);

    view.scrollTo(parked - 50);
    if (gesture === "touch") view.touchEnd();
    view.rows(ids(1, 28));
    expect(view.top()).toBeCloseTo(parked - 50, 0);
  });

  it("shrinks sendReserve when scrolling up in a non-virtualized thread and restores TAIL when scrolling back down", () => {
    const view = harness(ids(1, 21), {}, { sendId: "21" });
    view.place(TAIL);
    view.send("21");
    const natural = view.naturalEnd();
    expect(view.max()).toBeGreaterThan(natural);

    act(() => {
      view.viewport().dispatchEvent(new WheelEvent("wheel", { deltaY: -40 }));
    });
    view.scrollTo(Math.max(0, natural - 300));
    expect(view.max()).toBe(natural);
    expect(view.atEnd()).toBe(false);

    view.scrollTo(natural);
    expect(view.current()).toEqual(TAIL);
    expect(view.atEnd()).toBe(true);
  });
});
