// meiva:note
// timeline.tsx component test — ItemView per-kind render + envelope split + system_marker dispatch + LifecycleChip + UnknownMarkerChip + InterruptedNotice + CopyButton. The test DOM lays nothing out, so the scroll tests below run on the `timelineLayout` model (view/timeline-test-mock.tsx). ChatMarkdown / PythonCode / ScrollArea are mocked as stubs to reduce noise and avoid the runtime complexity of react-markdown / Prism / base-ui.
// meiva:link ui/web/src/docs/frontend-components/timeline-view/timeline-view.md

import { fireEvent, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { fakeBrowser } from "@/lib/browser/testing";
import type { BackendTimelineItem } from "@/lib/contracts/types";
import { ChatMarkdownMock, ScrollAreaMock, cleanupTimelineTest, makeItem, render, windowLimitsState, timelineLayout } from "./view/timeline-test-mock";

vi.mock("@/components/content/markdown", () => ({ ChatMarkdown: ChatMarkdownMock }));
vi.mock("@/components/ui/scroll-area", () => ({ ScrollArea: ScrollAreaMock }));
import { TimelineView } from ".";

afterEach(cleanupTimelineTest);
describe("TimelineView accessibility", () => {
  it("marks a waiting queued message with a Queued label", () => {
    render(<TimelineView items={[
      makeItem({
        item_id: "queued",
        kind: "user_message",
        source: "user",
        payload: "Wait for the running turn",
        queued: true,
      }),
    ]} />);
    expect(screen.getByTestId("queued-message").textContent).toContain("Queued");
  });

  it("marks a waiting queued peer message in its collapsed turn and open card", () => {
    render(<TimelineView items={[
      makeItem({
        item_id: "queued-peer",
        kind: "system_note",
        note_type: "peer_message",
        source: "agent:0190a000-0000-7000-8000-00000000f00f",
        payload: "Wait for the running turn",
        queued: true,
      }),
    ]} />);
    expect(screen.getByTestId("queued-message").textContent).toContain("Queued");
    fireEvent.click(screen.getByTestId("turn-toggle"));
    expect(screen.getByTestId("queued-message").textContent).toContain("Queued");
  });

  it("is a polite log and announces turn boundaries without streaming chunks", () => {
    const { rerender } = render(<TimelineView items={[]} />);
    const log = screen.getByRole("log");
    expect(log.getAttribute("aria-live")).toBe("polite");
    expect(log.getAttribute("aria-relevant")).toBe("additions");
    expect(screen.queryByTestId("timeline-turn-announcement")).toBeNull();

    rerender(<TimelineView items={[]} turnActive />);
    expect(screen.getByTestId("timeline-turn-announcement").textContent).toBe("Agent is responding.");

    rerender(
      <TimelineView
        turnActive
        items={[makeItem({ item_id: "streaming", kind: "assistant_message", payload: "A streaming chunk" })]}
      />,
    );
    expect(log.querySelector('[data-item-id="streaming"]')?.getAttribute("aria-live")).toBe("off");
    expect(screen.getByTestId("timeline-turn-announcement").textContent).toBe("Agent is responding.");

    rerender(<TimelineView items={[]} />);
    expect(screen.getByTestId("timeline-turn-announcement").textContent).toBe("Agent response complete.");
  });
});

describe("timeline document work", () => {
  it("skips its render when the page re-renders with identical props", () => {
    const items = [makeItem({ kind: "assistant_message", payload: "steady" })];
    const onLoadOlder = vi.fn();
    const { rerender } = render(<TimelineView items={items} threadKey="memo" onLoadOlder={onLoadOlder} />);
    const reads = windowLimitsState.reads;
    // meiva:note
    // Parent-only re-renders (e.g. composer upload progress) must not re-run TimelineView.
    rerender(<TimelineView items={items} threadKey="memo" onLoadOlder={onLoadOlder} />);
    expect(windowLimitsState.reads).toBe(reads);
    rerender(<TimelineView items={[...items]} threadKey="memo" onLoadOlder={onLoadOlder} />);
    expect(windowLimitsState.reads).toBeGreaterThan(reads);
  });

  it("reuses turn summaries for view changes and refreshes them when items change", () => {
    const code = makeItem({
      item_id: "1.0",
      kind: "tool_call",
      payload: "meiva.files.read('first')",
      sdk_calls: [{ method: "files.read", count: 1 }],
    });
    // meiva:note
    // Reading committed SDK calls is part of deriving the turn summary.
    // Expanding/collapsing and parent-only updates must not re-read historical data.
    const calls = vi.fn(() => [{ method: "files.read", count: 1 }]);
    Object.defineProperty(code, "sdk_calls", { get: calls });
    const items = [code];
    const { rerender } = render(<TimelineView items={items} threadKey="first" />);
    expect(calls).toHaveBeenCalled();
    expect(screen.getByTestId("turn-toggle").getAttribute("aria-expanded")).toBe("false");
    expect(screen.queryByTestId("python-code")).toBeNull();
    calls.mockClear();
    rerender(<TimelineView items={items} threadKey="first" />);
    expect(calls).not.toHaveBeenCalled();

    fireEvent.click(screen.getByTestId("turn-toggle"));
    expect(screen.getByTestId("turn-toggle").getAttribute("aria-expanded")).toBe("true");
    fireEvent.click(screen.getByTestId("card-toggle"));
    expect(screen.getByTestId("python-code").textContent).toBe("meiva.files.read('first')");
    calls.mockClear();
    rerender(<TimelineView items={items} threadKey="first" />);
    expect(calls).not.toHaveBeenCalled();

    const next = makeItem({
      ...code,
      payload: "meiva.files.read('updated')",
      sdk_calls: [{ method: "files.read", count: 2 }],
    });
    rerender(<TimelineView items={[next]} threadKey="first" />);
    expect(screen.getByTestId("turn-toggle").closest("[data-turn-header]")?.textContent).toContain("files.read × 2");
    expect(screen.getByTestId("python-code").textContent).toBe("meiva.files.read('updated')");

    rerender(
      <TimelineView
        items={[makeItem({ kind: "assistant_message", payload: "another conversation" })]}
        threadKey="second"
      />,
    );
    expect(screen.queryByTestId("turn-toggle")).toBeNull();
    expect(screen.getByTestId("chat-markdown").textContent).toBe("another conversation");
  });
});

describe("CopyButton click behavior", () => {
  it("click copy → asks the page to copy the chat text", async () => {
    const browser = fakeBrowser();
    render(
      <TimelineView
        items={[makeItem({ kind: "assistant_message", payload: "to copy" })]}
      />,
      { browser },
    );
    fireEvent.click(screen.getByLabelText("Copy message"));
    await waitFor(() => expect(browser.actions.copied).toEqual(["to copy"]));
  });

  it("shows the Copied feedback once the page accepted the copy", async () => {
    const browser = fakeBrowser();
    render(
      <TimelineView
        items={[makeItem({ kind: "assistant_message", payload: "fallback text" })]}
      />,
      { browser },
    );
    fireEvent.click(screen.getByLabelText("Copy message"));
    await waitFor(() => expect(screen.getByLabelText("Copied")).toBeTruthy());
  });
});

describe("touch drag vs streaming pin", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  // meiva:note
  // One reply that streams taller; the viewport is 600px and the mouse bottom zone 30px.
  function streamingReply() {
    let height = 1000;
    const layout = timelineLayout({ rowHeight: () => height });
    render(<TimelineView items={[makeItem({ item_id: "10.0", kind: "assistant_message", payload: "ten" })]} />);
    return { layout, grow: (by: number) => { height += by; layout.resize(); } };
  }

  it("a layout change during an active touch drag does not pin; release beyond the zone stops following", () => {
    const { layout, grow } = streamingReply();
    expect(layout.top()).toBe(layout.naturalEnd());

    layout.touchStart();
    const dragged = layout.naturalEnd() - 20;
    layout.scrollTo(dragged);
    expect(layout.top()).toBe(dragged);
    // meiva:note
    // A chunk lands mid-drag: the viewport stays under the finger.
    grow(150);
    expect(layout.top()).toBe(dragged);
    grow(150);
    expect(layout.top()).toBe(dragged);

    // meiva:note
    // The finger lifts beyond the zone: following stops and the next chunk leaves the reader.
    layout.touchEnd();
    grow(150);
    expect(layout.top()).toBe(dragged);
  });

  it("the pin returns once the user drags back to the bottom and releases there", () => {
    const { layout, grow } = streamingReply();
    layout.touchStart();
    layout.scrollTo(200);
    layout.touchEnd();
    grow(200);
    expect(layout.top()).toBe(200);

    layout.touchStart();
    layout.scrollTo(layout.naturalEnd());
    layout.touchEnd();
    grow(200);
    expect(layout.top()).toBe(layout.naturalEnd());
  });
});

describe("bounded timeline history", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it("fills a short cold viewport but layout echoes never walk more than two pages", () => {
    const layout = timelineLayout();
    const loadOlder = vi.fn();
    const item = (id: number) => makeItem({ item_id: `${id}.0`, kind: "assistant_message", payload: `row ${id}` });
    const { rerender } = render(<TimelineView threadKey="42" items={[item(30)]}
      hasMoreOlder onLoadOlder={loadOlder} />);
    expect(layout.scrollHeight()).toBe(600);
    expect(loadOlder).toHaveBeenCalledTimes(1); // first screen still fills
    // meiva:note
    // The fill reads history the reader never asked for, so it must not present
    // the loading strip above the messages.
    // meiva:link ui/web/src/docs/frontend-components/timeline-view/history-paging.md
    expect(loadOlder).toHaveBeenCalledWith("background");
    for (let i = 0; i < 8; i++) layout.resize();
    expect(loadOlder).toHaveBeenCalledTimes(1);

    rerender(<TimelineView threadKey="42" items={[item(30)]}
      hasMoreOlder loadingOlder onLoadOlder={loadOlder} />);
    rerender(<TimelineView threadKey="42" items={[item(20), item(30)]}
      hasMoreOlder onLoadOlder={loadOlder} />);
    layout.resize();
    expect(loadOlder).toHaveBeenCalledTimes(2);
    rerender(<TimelineView threadKey="42" items={[item(20), item(30)]}
      hasMoreOlder loadingOlder onLoadOlder={loadOlder} />);
    rerender(<TimelineView threadKey="42" items={[item(10), item(20), item(30)]}
      hasMoreOlder onLoadOlder={loadOlder} />);
    // meiva:note
    // The opening is placed once the fill ends: the runway opens above a log that, with its slack,
    // fills the viewport.
    expect(layout.scrollHeight()).toBe(900);
    for (let i = 0; i < 8; i++) layout.resize();
    expect(loadOlder).toHaveBeenCalledTimes(2);
  });

  it("does not load from layout changes when the viewport already scrolls", () => {
    const layout = timelineLayout({ rowHeight: 1200 });
    const loadOlder = vi.fn();
    render(<TimelineView threadKey="42" items={[makeItem({ item_id: "30.0", kind: "assistant_message", payload: "tail" })]}
      hasMoreOlder onLoadOlder={loadOlder} />);
    expect(layout.scrollHeight()).toBeGreaterThan(600);
    for (let i = 0; i < 10; i++) layout.resize();
    expect(loadOlder).not.toHaveBeenCalled();
  });

  it("pages on from the reader's input while landed rows leave the runway in view, never from the held position", () => {
    const heights: Record<string, number> = { "90.0": 100 };
    const layout = timelineLayout({ rowHeight: (row) => heights[row.dataset.itemId ?? ""] ?? 1200 });
    const loadOlder = vi.fn();
    const item = (id: number) => makeItem({ item_id: `${id}.0`, kind: "assistant_message", payload: `row ${id}` });
    const view = (rows: BackendTimelineItem[], loadingOlder = false) => (
      <TimelineView threadKey="42" items={rows} hasMoreOlder loadingOlder={loadingOlder} onLoadOlder={loadOlder} />
    );
    const { rerender } = render(view([item(100)]));
    layout.scrollTo(500);
    expect(loadOlder).not.toHaveBeenCalled();
    layout.scrollTo(0);
    expect(loadOlder).toHaveBeenCalledOnce();

    const readingTop = layout.rowTop("100.0");
    rerender(view([item(100)], true));
    rerender(view([item(90), item(100)]));
    expect(layout.rowTop("100.0")).toBe(readingTop);
    expect(layout.top()).toBe(112);
    // meiva:note
    // The held position's own scroll event is the writer's, not the reader's: it requests nothing.
    // The reader still sees blank above the landed row, and their next notch asks for the next page.
    layout.echo();
    expect(loadOlder).toHaveBeenCalledOnce();
    layout.wheel(-10);
    expect(loadOlder).toHaveBeenCalledTimes(2);

    const nextTop = layout.rowTop("100.0");
    rerender(view([item(90), item(100)], true));
    rerender(view([item(80), item(90), item(100)]));
    expect(layout.rowTop("100.0")).toBe(nextTop);
    expect(layout.top()).toBe(102 + 1212);
    layout.echo();
    layout.resize();
    expect(loadOlder).toHaveBeenCalledTimes(2);
    layout.scrollTo(299);
    expect(loadOlder).toHaveBeenCalledTimes(3);
  });
});

// meiva:note
// The gap above the composer's rule is the list's share (`timeline-log`: 1.5rem, or what a taller
// footer needs) plus the composer's (pt-0.5), and the list's share only reaches the rule because the
// log keeps a trailing element to hold it — the last row overflows the log instead when that element
// goes.
// meiva:link ui/web/src/docs/frontend-components/home-shell-chrome/home-shell-chrome.md
describe("the gap above the composer rule", () => {
  it("keeps the list's share of the gap in timeline-log, and a trailing element to hold it", () => {
    render(<TimelineView items={[
      makeItem({ item_id: "1.0", kind: "assistant_message", payload: "one" }),
      makeItem({ item_id: "2.0", kind: "assistant_message", payload: "two" }),
    ]} />);
    const log = screen.getByRole("log");
    expect(log.className).toContain("timeline-log");
    expect(log.className).not.toMatch(/\bpb-/);
    expect(log.className).toContain("space-y-3");
    expect(log.lastElementChild?.getAttribute("data-virtual-group")).toBeNull();
  });
});
