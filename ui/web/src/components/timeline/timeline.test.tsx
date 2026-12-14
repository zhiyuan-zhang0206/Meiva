// meiva:note
// timeline.tsx component test — ItemView per-kind render + envelope split + system_marker dispatch + LifecycleChip + UnknownMarkerChip + InterruptedNotice + CopyButton. The test DOM lays nothing out, so the scroll tests below run on the `timelineLayout` model (view/timeline-test-mock.tsx). ChatMarkdown / PythonCode / ScrollArea are mocked as stubs to reduce noise and avoid the runtime complexity of react-markdown / Prism / base-ui.
// meiva:link ui/web/src/docs/frontend-components/timeline-view/timeline-view.md

import { fireEvent, screen, waitFor } from "@testing-library/react";
import { useEffect, useSyncExternalStore } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { fakeBrowser } from "@/lib/browser/testing";
import { adaptFrozenTimelinePage, type FrozenChatTimelinePage } from "@/lib/timeline/frozen-chat";
import { RuntimeTimelinePool } from "@/lib/timeline/runtime-timeline-pool";
import { ChatMarkdownMock, ScrollAreaMock, cleanupTimelineTest, historyWheel, makeItem, pullOlderAtTop, render, settingsState, timelineLayout } from "./view/timeline-test-mock";

vi.mock("@/components/content/markdown", () => ({ ChatMarkdown: ChatMarkdownMock }));
vi.mock("@/components/ui/scroll-area", () => ({ ScrollArea: ScrollAreaMock }));
import { TimelineView } from ".";

afterEach(cleanupTimelineTest);
describe("TimelineView accessibility", () => {
  it("opens delivery failure details from the affected user message", async () => {
    const prompt = makeItem({ item_id: "1.0", kind: "inbound_chat", source: "user", payload: "First message" });
    render(<TimelineView items={[
      { ...prompt, ownerSendNotSubmitted: true },
      { ...prompt, item_id: "2.0", payload: "Next message" },
    ]} />);
    const detail = "This message did not reach the agent. Please send it again.";
    const trigger = screen.getByRole("button", { name: "Message not delivered" });
    expect(trigger.closest("[data-item-id]")?.getAttribute("data-item-id")).toBe(prompt.item_id);
    expect(trigger.getAttribute("title")).toBe(detail);
    expect(screen.queryByText(detail)).toBeNull();
    fireEvent.click(trigger);
    const notice = await screen.findByRole("dialog", { name: "Message not delivered" });
    expect(notice.textContent).toBe(detail);
    fireEvent.keyDown(notice, { key: "Escape" });
    expect(screen.queryByText(detail)).toBeNull();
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
        items={[makeItem({ item_id: "streaming", kind: "agent_chat", payload: "A streaming chunk" })]}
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
    const items = [makeItem({ kind: "agent_chat", payload: "steady" })];
    const onLoadOlder = vi.fn();
    const { rerender } = render(<TimelineView items={items} threadKey="memo" onLoadOlder={onLoadOlder} />);
    const reads = settingsState.reads;
    // meiva:note
    // Parent-only re-renders (e.g. composer upload progress) must not re-run TimelineView.
    rerender(<TimelineView items={items} threadKey="memo" onLoadOlder={onLoadOlder} />);
    expect(settingsState.reads).toBe(reads);
    rerender(<TimelineView items={[...items]} threadKey="memo" onLoadOlder={onLoadOlder} />);
    expect(settingsState.reads).toBeGreaterThan(reads);
  });

  it("reuses turn summaries for view changes and refreshes them when items change", () => {
    const code = makeItem({
      item_id: "1.0",
      kind: "agent_code",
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
        items={[makeItem({ kind: "agent_chat", payload: "another conversation" })]}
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
        items={[makeItem({ kind: "agent_chat", payload: "to copy" })]}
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
        items={[makeItem({ kind: "agent_chat", payload: "fallback text" })]}
      />,
      { browser },
    );
    fireEvent.click(screen.getByLabelText("Copy message"));
    await waitFor(() => expect(screen.getByLabelText("Copied")).toBeTruthy());
  });
});

describe("touch drag vs streaming pin (#1016)", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  // meiva:note
  // One reply that streams taller; the viewport is 600px and the mouse bottom zone 30px.
  function streamingReply() {
    let height = 1000;
    const layout = timelineLayout({ rowHeight: () => height });
    render(<TimelineView items={[makeItem({ item_id: "10.0", kind: "agent_chat", payload: "ten" })]} />);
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

describe("bounded timeline history (#4702)", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it("fills a short cold viewport but layout echoes never walk more than two pages", () => {
    const layout = timelineLayout();
    const loadOlder = vi.fn();
    const item = (id: number) => makeItem({ item_id: `${id}.0`, kind: "agent_chat", payload: `row ${id}` });
    const { rerender } = render(<TimelineView threadKey="42" items={[item(30)]}
      hasMoreOlder onLoadOlder={loadOlder} />);
    expect(layout.scrollHeight()).toBe(600);
    expect(loadOlder).toHaveBeenCalledTimes(1); // first screen still fills
    // meiva:note
    // The fill reads history the reader never asked for, so it must not present
    // the loading strip above the messages (user report 2026-10-29).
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
    expect(layout.scrollHeight()).toBe(600);
    for (let i = 0; i < 8; i++) layout.resize();
    expect(loadOlder).toHaveBeenCalledTimes(2);
  });

  it("does not load from layout changes when the viewport already scrolls", () => {
    const layout = timelineLayout({ rowHeight: 1200 });
    const loadOlder = vi.fn();
    render(<TimelineView threadKey="42" items={[makeItem({ item_id: "30.0", kind: "agent_chat", payload: "tail" })]}
      hasMoreOlder onLoadOlder={loadOlder} />);
    expect(layout.scrollHeight()).toBeGreaterThan(600);
    for (let i = 0; i < 10; i++) layout.resize();
    expect(loadOlder).not.toHaveBeenCalled();
  });

  it("loads one page per upward gesture and ignores compensation and momentum after the page lands", () => {
    const layout = timelineLayout({ rowHeight: (row) => row.dataset.itemId === "90.0" ? 300 : 1200 });
    const loadOlder = vi.fn();
    const item = (id: number) => makeItem({ item_id: `${id}.0`, kind: "agent_chat", payload: `row ${id}` });
    const items = [item(100)];
    const { rerender } = render(
      <TimelineView threadKey="42" items={items} hasMoreOlder onLoadOlder={loadOlder} />,
    );
    const viewport = layout.viewport();
    layout.scrollTo(500);
    layout.scrollTo(0);
    expect(loadOlder).not.toHaveBeenCalled();
    pullOlderAtTop(viewport);
    expect(loadOlder).toHaveBeenCalledOnce();

    const readingTop = layout.rowTop("100.0");
    rerender(<TimelineView threadKey="42" items={items} hasMoreOlder loadingOlder onLoadOlder={loadOlder} />);
    rerender(<TimelineView threadKey="42" items={[item(90), ...items]} hasMoreOlder onLoadOlder={loadOlder} />);
    // meiva:note
    // The landed page sits above the reading row, which keeps its place: 300px plus the row gap.
    expect(layout.rowTop("100.0")).toBe(readingTop);
    expect(layout.top()).toBe(312);
    layout.echo();
    for (let i = 0; i < 6; i++) {
      expect(historyWheel(viewport, -100, true).defaultPrevented).toBe(true);
    }
    expect(layout.top()).toBe(312);
    expect(loadOlder).toHaveBeenCalledOnce();

    historyWheel(viewport, 40, false);
    layout.scrollTo(0);
    historyWheel(viewport, -100, true);
    expect(loadOlder).toHaveBeenCalledOnce();
    historyWheel(viewport, 40, false);
    layout.scrollTo(0);
    pullOlderAtTop(viewport);
    expect(loadOlder).toHaveBeenCalledTimes(2);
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
      makeItem({ item_id: "1.0", kind: "agent_chat", payload: "one" }),
      makeItem({ item_id: "2.0", kind: "agent_chat", payload: "two" }),
    ]} />);
    const log = screen.getByRole("log");
    expect(log.className).toContain("timeline-log");
    expect(log.className).not.toMatch(/\bpb-/);
    expect(log.className).toContain("space-y-3");
    expect(log.lastElementChild?.getAttribute("data-virtual-group")).toBeNull();
  });
});

const agent = 42;
const at = "2026-12-13T07:55:00.000Z";
const options = { agentId: agent, snapshotAt: "2026-12-13T08:25:14.000Z" } as const;
const reply = (id: string, content: string | null) => ({
  id, legacy_id: id, kind: "reply" as const, created_at: at, content,
  reply_unavailable: content === null, attachment_unavailable: false, seen: true,
});
const input = (id: string, content: string, attachment = false) => ({
  id, legacy_id: id, kind: "input" as const, created_at: at, content,
  reply_unavailable: false, attachment_unavailable: attachment, seen: null,
});
const newest: FrozenChatTimelinePage = {
  entries: [reply("6", "Latest confirmed reply"), input("5", "Newest original question"), reply("4", null)],
  next_after_id: "4",
};
const older: FrozenChatTimelinePage = {
  entries: [reply("3", "Earlier confirmed reply"), input("2", "Earlier original question", true), input("1", "First question")],
  next_after_id: null,
};

function FrozenView({ pool }: { pool: RuntimeTimelinePool }) {
  const view = useSyncExternalStore(
    (listener) => pool.subscribeView(agent, listener), () => pool.getView(agent),
  );
  useEffect(() => pool.select(agent), [pool]);
  return <TimelineView items={view.items} threadKey="synthetic-frozen-agent"
    loading={!view.ready} hasMoreOlder={view.hasMoreOlder} loadingOlder={view.loadingOlder}
    onLoadOlder={() => pool.loadOlder(agent)} turnActive={view.working}
  />;
}

it("renders signed frozen pages in the original TimelineView and scrolls back to the latest reply", async () => {
  const layout = timelineLayout({ rowHeight: 550 });
  const calls: string[] = [];
  const pool = new RuntimeTimelinePool({
    getRuntimeTimeline: (_agent, selector) => {
      if (selector === undefined || !("before_seq" in selector)) {
        calls.push("newest");
        return Promise.resolve(adaptFrozenTimelinePage(newest, { ...options, direction: "tail" }));
      }
      calls.push(selector.before_seq);
      return Promise.resolve(adaptFrozenTimelinePage(older, { ...options, direction: "older", headSeq: "6" }));
    },
  }, Date.now);
  try {
    render(<FrozenView pool={pool} />);
    await screen.findByText("Latest confirmed reply");
    expect(calls).toEqual(["newest"]);
    expect(pool.getView(agent).items.map(({ runtimeSeq }) => runtimeSeq)).toEqual(["4", "5", "6"]);
    expect(layout.top()).toBe(layout.naturalEnd());

    layout.scrollTo(0);
    pullOlderAtTop(layout.viewport());
    await waitFor(() => expect(calls).toEqual(["newest", "4"]));
    await screen.findByText("Earlier original question");
    expect(pool.getView(agent).items.map(({ runtimeSeq }) => runtimeSeq)).toEqual(["1", "2", "3", "4", "5", "6"]);
    expect(screen.getByText("Attachment unavailable in this archive.")).toBeTruthy();
    expect(document.querySelector("img")).toBeNull();
    expect(pool.getView(agent).items[3]?.payload).toBe("status:Content is unavailable in this archive.");

    fireEvent.click(screen.getByRole("button", { name: "Scroll down" }));
    layout.finishSmooth();
    expect(layout.top()).toBe(layout.naturalEnd());
    expect(screen.queryByTestId("scroll-to-bottom")).toBeNull();
  } finally {
    pool.dispose();
  }
});
