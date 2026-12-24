import { readFileSync } from "node:fs";
import { join } from "node:path";
import { act, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { fakeBrowser } from "@/lib/browser/testing";
import { ChatMarkdownMock, ScrollAreaMock, cleanupTimelineTest, makeItem, render, timelineLayout } from "./timeline-test-mock";
vi.mock("@/components/content/markdown", () => ({ ChatMarkdown: ChatMarkdownMock }));
vi.mock("@/components/ui/scroll-area", () => ({ ScrollArea: ScrollAreaMock }));
import { TimelineView } from "..";
afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  cleanupTimelineTest();
});

// meiva:note
// A send is not a placement: the reader's own message arrives like any other row. A reader who
// follows the tail keeps following it, a reader in history keeps their place, and no space opens
// below the conversation.
// meiva:link ui/web/src/docs/frontend-components/timeline-view/send-anchor.md

const earlier = makeItem({ item_id: "1.0", kind: "user_message", payload: "envelope:earlier", inbound_id: 3, source: "user" });
const sent = makeItem({ item_id: "2.0", kind: "user_message", payload: "envelope:mine", inbound_id: 7, source: "user" });
const reply = makeItem({ item_id: "3.0", kind: "assistant_message", payload: "reply" });

// meiva:note
// The earlier message overflows the 600px viewport; the reply's height is what streams.
function layout() {
  const heights: Record<string, number> = { "1.0": 1000, "2.0": 100, "3.0": 100 };
  const model = timelineLayout({ rowHeight: (row) => heights[row.dataset.itemId ?? ""] });
  const grow = (id: string, height: number) => {
    heights[id] = height;
    model.resize();
  };
  return { ...model, grow };
}
const arrow = () => screen.queryByTestId("scroll-to-bottom");

describe("a send", () => {
  it("keeps a following reader on the tail while the sent message and the reply arrive", () => {
    const model = layout();
    const view = render(<TimelineView items={[earlier]} />);
    expect(model.top()).toBe(model.naturalEnd());
    view.rerender(<TimelineView items={[earlier, sent]} />);
    model.echo();
    expect(model.top()).toBe(model.naturalEnd());
    view.rerender(<TimelineView items={[earlier, sent, reply]} />);
    model.grow("3.0", 1200);
    expect(model.top()).toBe(model.naturalEnd());
    expect(model.max()).toBe(model.naturalEnd());
    expect(arrow()).toBeNull();
  });

  it("leaves a reader in history where they are, and the arrow takes them to the tail", () => {
    const model = layout();
    const view = render(<TimelineView items={[earlier]} />);
    model.scrollTo(100);
    view.rerender(<TimelineView items={[earlier, sent, reply]} />);
    model.grow("3.0", 800);
    expect(model.top()).toBe(100);
    expect(model.max()).toBe(model.naturalEnd());
    act(() => { screen.getByRole("button", { name: "Scroll down" }).click(); });
    expect(model.smoothTarget()).toBe(model.naturalEnd());
    model.finishSmooth();
    expect(model.top()).toBe(model.naturalEnd());
  });

  it("an upward wheel leaves a followed tail before the next output arrives", () => {
    const model = layout();
    const view = render(<TimelineView items={[earlier, sent]} />);
    const tail = model.top();
    expect(tail).toBe(model.naturalEnd());
    act(() => { model.viewport().dispatchEvent(new WheelEvent("wheel", { deltaY: -8, bubbles: true })); });
    view.rerender(<TimelineView items={[earlier, sent, reply]} />);
    expect(model.top()).toBe(tail);
    model.scrollTo(tail - 8);
    model.grow("3.0", 400);
    expect(model.top()).toBe(tail - 8);
  });

  it("follows again once the reader scrolls back to the bottom", () => {
    const model = layout();
    const view = render(<TimelineView items={[earlier, sent, reply]} />);
    model.grow("3.0", 1200);
    model.scrollTo(200);
    model.grow("3.0", 1300);
    expect(model.top()).toBe(200);
    model.scrollTo(model.naturalEnd());
    model.grow("3.0", 1800);
    expect(model.top()).toBe(model.naturalEnd());
    view.unmount();
  });

  it("mobile coarse-pointer slight upward touch drag leaves tail without pullback while streaming grows", () => {
    const browser = fakeBrowser({ media: { "(pointer: coarse)": true } });
    const model = layout();
    const view = render(<TimelineView items={[earlier, sent]} />, { browser });
    const tail = model.naturalEnd();
    expect(model.top()).toBe(tail);

    model.touchStart(500);
    model.touchMove(508);
    model.scrollTo(tail - 8);
    model.touchEnd();
    model.writes.length = 0;

    view.rerender(<TimelineView items={[earlier, sent, reply]} />);
    model.grow("3.0", 800);
    expect(model.top()).toBe(tail - 8);
    expect(model.writes).toEqual([]);

    model.scrollTo(model.naturalEnd());
    model.grow("3.0", 1200);
    expect(model.top()).toBe(model.naturalEnd());
    view.unmount();
  });
});

// meiva:note
// The composer dock rises over the timeline's bottom edge. The slack below the log is the dock's
// rise, so the last row of a reader on the tail stays right above the dock as it grows and shrinks,
// and a reader in history keeps their row through both.
// meiva:link ui/web/src/docs/frontend-components/timeline-view/send-anchor.md
const VIEWPORT = 600;
const lastRowBottom = (model: ReturnType<typeof timelineLayout>, id: string, height: number) => model.rowTop(id) + height;

describe("the composer dock over the timeline's bottom edge", () => {
  it("a growing dock lifts a reader on the tail by its growth, clear of the dock", () => {
    const model = layout();
    const view = render(<TimelineView items={[earlier, sent]} bottomOverlayHeight={0} />);
    const restingTail = model.top();
    const restingRowTop = model.rowTop("2.0");

    view.rerender(<TimelineView items={[earlier, sent]} bottomOverlayHeight={180} />);
    expect(model.top()).toBe(restingTail + 180);
    expect(model.rowTop("2.0")).toBe(restingRowTop - 180);
    expect(model.top()).toBe(model.max());
    expect(lastRowBottom(model, "2.0", 100)).toBeLessThanOrEqual(VIEWPORT - 180);
    expect(arrow()).toBeNull();
    view.unmount();
  });

  it("a shrinking dock brings a reader on the tail back down with it, leaving no blank band", () => {
    const model = layout();
    const view = render(<TimelineView items={[earlier, sent]} bottomOverlayHeight={0} />);
    const restingTail = model.top();
    const restingRowTop = model.rowTop("2.0");

    view.rerender(<TimelineView items={[earlier, sent]} bottomOverlayHeight={180} />);
    // Part of the way down (one panel for a shorter one), then all of it.
    for (const height of [70, 0]) {
      view.rerender(<TimelineView items={[earlier, sent]} bottomOverlayHeight={height} />);
      expect(model.slack()).toBe(height);
      expect(model.top()).toBe(restingTail + height);
      expect(model.rowTop("2.0")).toBe(restingRowTop - height);
      expect(model.top()).toBe(model.max());
      expect(arrow()).toBeNull();
    }

    // Still following: the next reply stays in view.
    view.rerender(<TimelineView items={[earlier, sent, reply]} bottomOverlayHeight={0} />);
    model.grow("3.0", 500);
    expect(model.top()).toBe(model.naturalEnd());
    view.unmount();
  });

  it("keeps a reader in history on their row while the dock opens and closes", () => {
    const model = layout();
    const view = render(<TimelineView items={[earlier, sent]} bottomOverlayHeight={0} />);
    model.scrollTo(120);
    const rowTop = model.rowTop("1.0");
    for (const height of [260, 0]) {
      view.rerender(<TimelineView items={[earlier, sent]} bottomOverlayHeight={height} />);
      expect(model.rowTop("1.0")).toBe(rowTop);
      expect(arrow()).not.toBeNull();
    }
    view.unmount();
  });

  it("stops a reader just above an open dock's tail at the end when the dock closes, and gives the row back", () => {
    const model = layout();
    const view = render(<TimelineView items={[earlier, sent]} bottomOverlayHeight={260} />);
    model.scrollTo(model.naturalEnd() - 100);
    const rowTop = model.rowTop("1.0");

    view.rerender(<TimelineView items={[earlier, sent]} bottomOverlayHeight={0} />);
    expect(model.top()).toBe(model.naturalEnd());
    expect(arrow()).toBeNull();

    view.rerender(<TimelineView items={[earlier, sent]} bottomOverlayHeight={260} />);
    expect(model.rowTop("1.0")).toBe(rowTop);
    view.unmount();
  });

  it("leaves a reader in history in place, lifts the arrow, and the arrow lands with the last row clear of the dock", () => {
    const model = layout();
    const view = render(<TimelineView items={[earlier, sent]} bottomOverlayHeight={0} />);
    model.scrollTo(120);
    const historyRowTop = model.rowTop("1.0");

    view.rerender(<TimelineView items={[earlier, sent]} bottomOverlayHeight={140} />);
    expect(model.top()).toBe(120);
    expect(model.rowTop("1.0")).toBe(historyRowTop);
    const downArrow = arrow();
    expect(downArrow).not.toBeNull();
    expect(downArrow!.parentElement!.style.getPropertyValue("--timeline-footer-h")).toBe("140px");

    act(() => { screen.getByRole("button", { name: "Scroll down" }).click(); });
    expect(model.smoothTarget()).toBe(model.max());
    model.finishSmooth();
    expect(model.top()).toBe(model.max());
    expect(lastRowBottom(model, "2.0", 100)).toBeLessThanOrEqual(VIEWPORT - 140);
    expect(arrow()).toBeNull();
    view.unmount();
  });

  it("lets a reader in history scroll by hand until the last row clears a dock that grew", () => {
    const model = layout();
    const view = render(<TimelineView items={[earlier, sent]} bottomOverlayHeight={0} />);
    model.scrollTo(120);
    view.rerender(<TimelineView items={[earlier, sent]} bottomOverlayHeight={260} />);

    model.scrollTo(model.scrollHeight());
    expect(lastRowBottom(model, "2.0", 100)).toBeLessThanOrEqual(VIEWPORT - 260);
    expect(model.top()).toBe(model.naturalEnd());
    view.unmount();
  });

  it("does not switch a history reader to tail when the viewport grows and clamps scrollTop with no overlay", () => {
    const model = layout();
    const view = render(<TimelineView items={[earlier, sent]} bottomOverlayHeight={0} />);
    model.scrollTo(450);
    expect(model.top()).toBe(450);

    model.setViewportHeight(800);
    model.resize();
    expect(model.top()).toBe(model.naturalEnd());

    view.rerender(<TimelineView items={[earlier, sent, reply]} bottomOverlayHeight={0} />);
    model.grow("3.0", 500);
    expect(model.top()).not.toBe(model.naturalEnd());
    view.unmount();
  });

  it("follows a delivered message that lands as the dock shrinks", () => {
    const model = layout();
    const view = render(<TimelineView items={[earlier]} bottomOverlayHeight={60} />);
    expect(model.top()).toBe(model.max());

    view.rerender(<TimelineView items={[earlier, sent]} bottomOverlayHeight={0} />);
    expect(model.slack()).toBe(0);
    expect(model.top()).toBe(model.naturalEnd());

    view.rerender(<TimelineView items={[earlier, sent, reply]} bottomOverlayHeight={0} />);
    model.grow("3.0", 600);
    expect(model.top()).toBe(model.naturalEnd());
    view.unmount();
  });

  it("lifts a short conversation only as far as the dock needs and lowers it again when the dock shrinks", () => {
    const model = timelineLayout({ viewportHeight: VIEWPORT, rowHeight: 200 });
    const view = render(<TimelineView items={[earlier, sent]} bottomOverlayHeight={0} />);
    expect(model.top()).toBe(0);
    const restingRowTop = model.rowTop("2.0");

    view.rerender(<TimelineView items={[earlier, sent]} bottomOverlayHeight={250} />);
    const lifted = model.top();
    expect(lifted).toBeGreaterThan(0);
    expect(lifted).toBe(model.max());
    expect(model.rowTop("2.0")).toBe(restingRowTop - lifted);
    expect(lastRowBottom(model, "2.0", 200)).toBeLessThanOrEqual(VIEWPORT - 250);

    view.rerender(<TimelineView items={[earlier, sent]} bottomOverlayHeight={0} />);
    expect(model.top()).toBe(0);
    expect(model.rowTop("2.0")).toBe(restingRowTop);
    view.unmount();
  });

  it("collapses a turn to the tail above the dock and stays on the tail when the dock shrinks", () => {
    const workItems = [
      earlier,
      makeItem({ item_id: "2.0", kind: "reasoning", payload: "step 1" }),
      makeItem({ item_id: "2.1", kind: "reasoning", payload: "step 2" }),
      makeItem({ item_id: "2.2", kind: "reasoning", payload: "step 3" }),
      makeItem({ item_id: "2.3", kind: "assistant_message", payload: "done" }),
    ];
    const heights: Record<string, number> = { "1.0": 1000, "2.0": 200, "2.1": 200, "2.2": 200, "2.3": 80 };
    const model = timelineLayout({ viewportHeight: VIEWPORT, rowHeight: (row) => heights[row.dataset.itemId ?? ""] ?? 80 });
    const view = render(<TimelineView items={workItems} bottomOverlayHeight={100} />);
    const toggle = screen.getByTestId("turn-toggle");
    act(() => { toggle.click(); });
    model.scrollTo(model.naturalEnd() - 200);
    act(() => { toggle.click(); });
    expect(toggle.getAttribute("aria-expanded")).toBe("false");
    expect(model.slack()).toBe(100);
    expect(model.top()).toBe(model.naturalEnd());
    expect(model.top()).toBe(model.max());
    expect(arrow()).toBeNull();

    const settled = model.top();
    view.rerender(<TimelineView items={workItems} bottomOverlayHeight={0} />);
    expect(model.top()).toBe(settled - 100);
    expect(model.top()).toBe(model.naturalEnd());
    view.unmount();
  });

  it("scrolls back to the latest message when scrollToBottomSignal increments after sending", () => {
    const model = layout();
    const view = render(<TimelineView items={[earlier, sent]} scrollToBottomSignal={0} />);
    model.scrollTo(0);
    expect(model.top()).toBe(0);

    view.rerender(<TimelineView items={[earlier, sent, reply]} scrollToBottomSignal={1} />);
    expect(model.smoothTarget()).toBe(model.naturalEnd());
    model.finishSmooth();
    model.grow("3.0", 500);
    expect(model.top()).toBe(model.naturalEnd());
    view.unmount();
  });
});

// meiva:note
// An expanded dock tab (Questions, Steps, Running, Schedules, Pending) leaves the arrow visible and
// clickable above the dock's top edge. The app stylesheet is applied so a
// rule that hides or disables the arrow under an open dock fails here.
// meiva:link ui/web/src/docs/frontend-state/shared-context/questions.md
describe("the down arrow above an expanded composer dock", () => {
  const OPEN_DOCK = 260;
  const appStylesheet = () => {
    const style = document.createElement("style");
    style.textContent = readFileSync(join(__dirname, "../../../app/globals.css"), "utf8");
    document.head.appendChild(style);
    return style;
  };
  const surface = (overlay: number) => (
    <div data-testid="timeline-surface">
      <TimelineView items={[earlier, sent]} bottomOverlayHeight={overlay} />
      <div data-testid="composer-dock-slot">
        <div data-testid="composer-dock" data-composer-dock="open" />
      </div>
    </div>
  );

  it("stays visible 1rem above the open dock and lands the last row clear of it", () => {
    const style = appStylesheet();
    const model = layout();
    const view = render(surface(0));
    model.scrollTo(120);
    view.rerender(surface(OPEN_DOCK));

    const downArrow = arrow()!;
    expect(downArrow).not.toBeNull();
    const computed = getComputedStyle(downArrow);
    expect(computed.display).not.toBe("none");
    expect(computed.visibility).not.toBe("hidden");
    expect(computed.pointerEvents).not.toBe("none");
    expect(downArrow.style.bottom).toBe("calc(1rem + var(--timeline-footer-h, 0px))");
    expect(downArrow.parentElement!.style.getPropertyValue("--timeline-footer-h")).toBe(`${OPEN_DOCK}px`);

    act(() => { screen.getByRole("button", { name: "Scroll down" }).click(); });
    expect(model.smoothTarget()).toBe(model.max());
    model.finishSmooth();
    expect(model.top()).toBe(model.max());
    expect(lastRowBottom(model, "2.0", 100)).toBeLessThanOrEqual(VIEWPORT - OPEN_DOCK);
    expect(arrow()).toBeNull();
    view.unmount();
    style.remove();
  });
});
