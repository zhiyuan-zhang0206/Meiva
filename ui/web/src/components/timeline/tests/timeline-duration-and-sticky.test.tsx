import { fireEvent, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { cleanupTimelineTest, makeItem, renderTimeline as render, timelineLayout } from "../view/timeline-test-mock";
import { TimelineView } from "..";
import { streamingParseIntervalMs } from "../item";
import { fakeBrowser } from "@/lib/browser/testing";
import { BAR_HEIGHT_PX, BAR_STICKY_TOP_GAP_PX } from "@/lib/layout/layout";
afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  cleanupTimelineTest();
});
describe("detail-block duration display", () => {
  it("swaps Working for the first drawable reply text in the same slot and leaves no Worked row", () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    const now = Date.now();
    const sentAt = now - 2_500;
    const sentIso = new Date(sentAt).toISOString();
    const prompt = {
      ...makeItem({ kind: "user_message", source: "user", item_id: "1.0", payload: "hello", created_at: sentIso }),
      browser_send_id: "web-send:chat",
    };
    const reply = (payload: string) => ({ ...makeItem({ kind: "assistant_message", item_id: "2.0", payload }), partial: true });
    const { rerender, unmount } = render(
      <TimelineView items={[prompt]} turnActive activeTurnStartedAt={sentIso} />,
    );
    expect(screen.getByTestId("user-message-bubble").textContent).toBe("hello");
    const header = screen.getByTestId("pending-live-activity-window");
    const slot = header.closest("[data-virtual-group]");
    expect(header.textContent).toContain("Working for 2s");
    expect(screen.queryByTestId("turn-toggle")).toBeNull();

    for (const pending of ["", "  \n", "**", "```", "```py\n", "![alt](https://exa"]) {
      rerender(<TimelineView items={[prompt, reply(pending)]} turnActive activeTurnStartedAt={sentIso} />);
      expect(screen.getByTestId("pending-live-activity-window").closest("[data-virtual-group]")).toBe(slot);
      expect(document.querySelector('[data-item-id="2.0"]')).toBeNull();
    }

    rerender(<TimelineView items={[prompt, reply("**an")]} turnActive activeTurnStartedAt={sentIso} />);
    expect(screen.queryByTestId("pending-live-activity-window")).toBeNull();
    expect(document.querySelector('[data-item-id="2.0"]')?.closest("[data-virtual-group]")).toBe(slot);
    expect(screen.getByText(/an/)).toBeTruthy();

    const settled = [prompt, { ...reply("**answer**"), partial: undefined, started_at: sentIso, ended_at: new Date(sentAt + 4_100).toISOString() }];
    rerender(<TimelineView items={settled} />);
    expect(document.querySelector('[data-item-id="2.0"]')?.closest("[data-virtual-group]")).toBe(slot);
    expect(screen.queryByTestId("worked-activity-window")).toBeNull();
    expect(screen.queryByTestId("turn-toggle")).toBeNull();
    unmount();
    render(<TimelineView items={settled} />);
    expect(screen.queryByTestId("worked-activity-window")).toBeNull();
    expect(screen.queryByTestId("pending-live-activity-window")).toBeNull();

    render(<TimelineView items={[prompt, makeItem({ kind: "assistant_message", item_id: "3.0", payload: "---" })]} />);
    expect(document.querySelector('[data-item-id="3.0"]')).not.toBeNull();
  });

  it("hands an external harness's live reply to its transcript row inside the same slot", () => {
    const sentAt = Date.now() - 2_000;
    const prompt = {
      ...makeItem({ kind: "user_message", source: "user", item_id: "h10.0", payload: "hi", created_at: new Date(sentAt).toISOString() }),
      browser_send_id: "web-send:ext",
    };
    const live = { ...makeItem({ kind: "assistant_message", item_id: "live.turn-1.n0", payload: "Hel" }), partial: true };
    const { rerender } = render(<TimelineView items={[prompt]} turnActive />);
    const slot = screen.getByTestId("pending-live-activity-window").closest("[data-virtual-group]");
    rerender(<TimelineView items={[prompt, { ...live, payload: " " }]} turnActive />);
    expect(screen.getByTestId("pending-live-activity-window").closest("[data-virtual-group]")).toBe(slot);

    rerender(<TimelineView items={[prompt, live]} turnActive />);
    expect(screen.queryByTestId("pending-live-activity-window")).toBeNull();
    expect(document.querySelector('[data-item-id="live.turn-1.n0"]')?.closest("[data-virtual-group]")).toBe(slot);

    const committed = makeItem({ kind: "assistant_message", item_id: "h11.0", payload: "Hello there" });
    rerender(<TimelineView items={[prompt, committed]} />);
    expect(document.querySelectorAll('[data-item-id^="live."]')).toHaveLength(0);
    expect(document.querySelector('[data-item-id="h11.0"]')?.closest("[data-virtual-group]")).toBe(slot);
    expect(screen.queryByTestId("worked-activity-window")).toBeNull();
    expect(screen.queryByTestId("turn-toggle")).toBeNull();
  });

  it("keeps Working continuous under a second turn after reply 1 settles until reply 2 swaps into the same slot", () => {
    const sentAt1 = Date.now() - 4_000;
    const sentAt2 = Date.now() - 2_000;
    const sentIso2 = new Date(sentAt2).toISOString();
    const first = {
      ...makeItem({ kind: "user_message", source: "user", item_id: "63.0", payload: "first", created_at: new Date(sentAt1).toISOString() }),
      browser_send_id: "web-send:first",
    };
    const reply1 = makeItem({ kind: "assistant_message", item_id: "64.1", payload: "Reply 1" });
    const second = {
      ...makeItem({ kind: "user_message", source: "user", item_id: "65.0", payload: "second", created_at: sentIso2 }),
      browser_send_id: "web-send:second",
    };
    const keepalive = { ...makeItem({ kind: "reasoning", item_id: "66.0", payload: "" }), partial: true };
    const reply2 = makeItem({ kind: "assistant_message", item_id: "66.1", payload: "Reply 2" });

    const { rerender } = render(<TimelineView items={[first, reply1, second]} turnActive activeTurnStartedAt={sentIso2} />);
    const slot2 = screen.getByTestId("pending-live-activity-window").closest("[data-virtual-group]");
    expect(screen.getByTestId("pending-live-activity-window").textContent).toContain("Working for 2s");

    rerender(<TimelineView items={[first, reply1, second, keepalive]} turnActive activeTurnStartedAt={sentIso2} />);
    expect(screen.getByTestId("pending-live-activity-window").closest("[data-virtual-group]")).toBe(slot2);

    rerender(<TimelineView items={[first, reply1, second, reply2]} turnActive activeTurnStartedAt={sentIso2} />);
    expect(screen.queryByTestId("pending-live-activity-window")).toBeNull();
    expect(document.querySelector('[data-item-id="66.1"]')?.closest("[data-virtual-group]")).toBe(slot2);
  });

  it("does not let a historical unanswered browser send hijack a new send or heartbeat Working clock", () => {
    const oldAt = Date.now() - 600_000;
    const newAt = Date.now() - 2_000;
    const newIso = new Date(newAt).toISOString();
    const historical = {
      ...makeItem({ kind: "user_message", source: "user", item_id: "5.0", payload: "cancelled earlier", created_at: new Date(oldAt).toISOString(), ended_at: new Date(oldAt + 500).toISOString() }),
      browser_send_id: "web-send:old",
    };
    const fresh = {
      ...makeItem({ kind: "user_message", source: "user", item_id: "6.0", payload: "new prompt", created_at: newIso }),
      browser_send_id: "web-send:new",
    };

    const { rerender } = render(<TimelineView items={[historical, fresh]} turnActive activeTurnStartedAt={newIso} />);
    expect(screen.getByTestId("pending-live-activity-window").textContent).toContain("Working for 2s");

    const wake = makeItem({ kind: "system_note", source: "schedule", inbound_id: 7, item_id: "6.5", payload: "Heartbeat", created_at: newIso });
    const hb = makeItem({ kind: "reasoning", item_id: "7.0", payload: "heartbeat step", started_at: newIso, ended_at: null });
    rerender(<TimelineView items={[historical, wake, hb]} turnActive activeTurnStartedAt={newIso} />);
    expect(screen.getByTestId("turn-toggle").textContent).toContain("Working for 2s");
  });

  it("keeps an expandable Worked row when observable detail precedes the reply, live or committed together", () => {
    const sentAt = Date.now() - 2_000;
    const sentIso = new Date(sentAt).toISOString();
    const prompt = {
      ...makeItem({ kind: "user_message", source: "user", item_id: "h1.0", payload: "hi", created_at: sentIso }),
      browser_send_id: "web-send:detail",
    };
    const thought = makeItem({ kind: "reasoning", item_id: "h2.0", payload: "public thought", started_at: sentIso, ended_at: new Date(sentAt + 900).toISOString() });
    const answer = makeItem({ kind: "assistant_message", item_id: "h3.0", payload: "Answer" });
    const { rerender } = render(<TimelineView items={[prompt]} turnActive activeTurnStartedAt={sentIso} />);
    const slot = screen.getByTestId("pending-live-activity-window").closest("[data-virtual-group]");
    rerender(<TimelineView items={[prompt, thought, answer]} />);
    const toggle = screen.getByTestId("turn-toggle");
    expect(toggle.closest("[data-virtual-group]")).toBe(slot);
    expect(toggle.textContent).toContain("Worked for 1s");
    expect(document.querySelector('[data-item-id="h3.0"]')?.closest("[data-virtual-group]")).not.toBe(slot);
    fireEvent.click(toggle);
    expect(screen.getByTestId("card-toggle")).toBeTruthy();
  });

  it("settles a system-note work block to Context in the same commit as the first drawable reply and never flashes Context when empty", () => {
    const sentAt = Date.now() - 2_000;
    const sentIso = new Date(sentAt).toISOString();
    const prompt = {
      ...makeItem({ kind: "user_message", source: "user", item_id: "42.0", payload: "hi", created_at: sentIso }),
      browser_send_id: "web-send:sysnote",
    };
    const note = makeItem({ kind: "system_note", source: "skill_recall", item_id: "43.0", payload: "Loaded skill", started_at: sentIso, ended_at: sentIso });
    const partialReply = { ...makeItem({ kind: "assistant_message", item_id: "44.1", payload: "READY" }), partial: true };
    const { rerender } = render(<TimelineView items={[prompt]} turnActive activeTurnStartedAt={sentIso} />);
    const slot = screen.getByTestId("pending-live-activity-window").closest("[data-virtual-group]");

    rerender(<TimelineView items={[prompt, note]} turnActive activeTurnStartedAt={sentIso} />);
    expect(screen.getByTestId("turn-toggle").closest("[data-virtual-group]")).toBe(slot);
    expect(screen.getByTestId("turn-toggle").textContent).toContain("Working for 2s");

    rerender(<TimelineView items={[prompt, note, partialReply]} turnActive activeTurnStartedAt={sentIso} />);
    expect(screen.getByTestId("turn-toggle").closest("[data-virtual-group]")).toBe(slot);
    expect(screen.getByTestId("turn-toggle").textContent).toBe("Context");
    expect(screen.queryByText(/Working for/)).toBeNull();
    expect(screen.getByText("READY")).toBeTruthy();

    rerender(<TimelineView items={[prompt]} turnActive={false} />);
    expect(screen.queryByTestId("pending-live-activity-window")).toBeNull();
    expect(screen.queryByTestId("worked-activity-window")).toBeNull();
    expect(screen.queryByTestId("turn-toggle")).toBeNull();
  });

  it("keeps the same Work group when public reasoning replaces the wait, then settles Worked from the send to the reply", () => {
    const sentAt = Date.now() - 3_000;
    const sentIso = new Date(sentAt).toISOString();
    const outbound = {
      ...makeItem({ kind: "user_message", source: "user", item_id: "1.0", payload: "hello", created_at: sentIso }),
      browser_send_id: "web-send:chat",
    };
    const { rerender } = render(<TimelineView items={[outbound]} turnActive activeTurnStartedAt={sentIso} />);
    const work = screen.getByTestId("pending-live-activity-window").closest("[data-turn-id]");
    const reasoning = makeItem({
      kind: "reasoning",
      item_id: "2.0",
      payload: "public reasoning",
      started_at: new Date(sentAt + 2_000).toISOString(),
      ended_at: null,
    });
    rerender(<TimelineView items={[outbound, reasoning]} turnActive activeTurnStartedAt={sentIso} />);
    expect(screen.getByTestId("turn-toggle").closest("[data-turn-id]")).toBe(work);
    // The step began after the send, and the seconds already shown stay.
    expect(screen.getByTestId("turn-toggle").textContent).toContain("Working for 3s");
    expect(screen.queryByTestId("pending-live-activity-window")).toBeNull();
    fireEvent.click(screen.getByTestId("turn-toggle"));
    expect(screen.getByTestId("card-toggle")).toBeTruthy();

    const measured = { ...reasoning, ended_at: new Date(sentAt + 6_000).toISOString() };
    const code = makeItem({
      kind: "tool_call",
      item_id: "2.1",
      payload: "tool code",
      started_at: new Date(sentAt + 6_000).toISOString(),
      ended_at: new Date(sentAt + 8_000).toISOString(),
    });
    const result = makeItem({
      kind: "tool_call_output",
      item_id: "3.0",
      payload: "done",
      started_at: new Date(sentAt + 8_000).toISOString(),
      ended_at: new Date(sentAt + 12_000).toISOString(),
    });
    const answer = makeItem({
      kind: "assistant_message",
      item_id: "4.0",
      payload: "answer",
      started_at: new Date(sentAt + 12_000).toISOString(),
      ended_at: new Date(sentAt + 16_000).toISOString(),
    });
    rerender(<TimelineView items={[outbound, measured, code, result, answer]} />);
    const settled = screen.getByTestId("turn-toggle");
    expect(settled.closest("[data-turn-id]")).toBe(work);
    expect(settled.textContent).toContain("Worked for 12s");
    expect(settled.getAttribute("aria-expanded")).toBe("true");
  });

  it("starts a block's Worked time at its first turn, not at an earlier harness switch", () => {
    const t0 = Date.parse("2026-12-09T04:22:00.000Z");
    const iso = (offsetMs: number) => new Date(t0 + offsetMs).toISOString();
    render(
      <TimelineView
        items={[
          makeItem({
            item_id: "e1.sw",
            kind: "system_note",
            source: "harness_handoff",
            payload: "Harness switched from antigravity to claude_code because the user requested a harness switch.",
            started_at: iso(-22 * 3_600_000),
            ended_at: iso(-22 * 3_600_000),
          }),
          makeItem({ item_id: "e1.1.0", kind: "reasoning", payload: "x", started_at: iso(0), ended_at: iso(3_000) }),
          makeItem({ item_id: "e1.1.1", kind: "tool_call", source: "Bash", payload: "ls", started_at: iso(3_000), ended_at: iso(3_300) }),
          makeItem({ item_id: "e1.1.2", kind: "tool_call_output", payload: "ok", started_at: iso(3_300), ended_at: iso(4_000) }),
          makeItem({ item_id: "e1.1.3", kind: "assistant_message", payload: "done", created_at: iso(4_000) }),
        ]}
      />,
    );
    expect(screen.getByTestId("turn-toggle").textContent).toContain("Worked for 4s");
  });

  const runToggle = () => screen.getByTestId("turn-toggle");
  it.each([
    ["empty reasoning start", { partial: true, started_at: new Date(Date.now() - 2_000).toISOString(), ended_at: null }],
  ])("shows a %s as an inline status until there are steps to expand", (_label, placeholder) => {
    render(
      <TimelineView
        turnActive
        activeTurnStartedAt={new Date(Date.now() - 2_000).toISOString()}
        items={[
          makeItem({ item_id: "1.0", kind: "user_message", source: "user", payload: "hello" }),
          makeItem({
            item_id: "2.0",
            kind: "reasoning",
            payload: "",
            ...placeholder,
          }),
        ]}
      />,
    );
    const pending = screen.getByTestId("pending-live-activity-window");
    expect(pending.textContent).toContain("Working for");
    expect(pending.querySelector("button, [aria-expanded]")).toBeNull();
    expect(screen.queryByTestId("turn-toggle")).toBeNull();
  });
  it("measures continuous wall-clock time across multi-turn work blocks without visible replies", () => {
    const MIN = 60_000;
    const now = Date.now();
    const base = now - 73 * MIN;
    const iso = (offsetMs: number) => new Date(base + offsetMs).toISOString();
    const liveItems = [
      makeItem({ item_id: "1.0", kind: "assistant_message", payload: "hi" }),
      makeItem({ item_id: "2.0", kind: "tool_call", payload: "x = 1", started_at: iso(0), ended_at: iso(1 * MIN) }),
      makeItem({ item_id: "3.0", kind: "tool_call_output", payload: "ok", started_at: iso(1 * MIN), ended_at: iso(10 * MIN) }),
      makeItem({ item_id: "4.0", kind: "system_note", note_type: "peer_message", source: "agent:211", payload: "next", started_at: iso(70 * MIN), ended_at: iso(70 * MIN) }),
      makeItem({ item_id: "5.0", kind: "tool_call", payload: "y = 2", started_at: iso(70 * MIN), ended_at: null }),
    ];
    const { rerender } = render(<TimelineView turnActive items={liveItems} />);
    expect(runToggle().textContent).toContain("Working for 73m");

    const settledItems = [
      ...liveItems.slice(0, -1),
      makeItem({ item_id: "5.0", kind: "tool_call", payload: "y = 2", started_at: iso(70 * MIN), ended_at: iso(71 * MIN) }),
      makeItem({ item_id: "6.0", kind: "tool_call_output", payload: "done", started_at: iso(71 * MIN), ended_at: iso(80 * MIN) }),
    ];
    rerender(<TimelineView items={settledItems} />);
    expect(runToggle().textContent).toContain("Worked for 80m");
  });

  it("counts work after a reply of the same turn from the end of that reply", () => {
    const now = Date.now();
    const turnStart = new Date(now - 12 * 60_000).toISOString();
    const block1End = new Date(now - 11 * 60_000).toISOString();
    const replyEnd = new Date(now - 2_000).toISOString();
    const baseItems = [
      makeItem({ item_id: "1.0", kind: "user_message", source: "user", payload: "go", started_at: turnStart, ended_at: turnStart }),
      makeItem({ item_id: "2.0", kind: "reasoning", payload: "step 1", started_at: turnStart, ended_at: block1End }),
      makeItem({ item_id: "3.0", kind: "assistant_message", payload: "progress update", turn_id: "t", started_at: block1End, created_at: replyEnd }),
    ];
    const untimedNote = makeItem({ item_id: "3.5", kind: "system_note", source: "sdk_hint", payload: "continuing", turn_id: "t", created_at: new Date(now - 1_000).toISOString() });
    const { rerender } = render(
      <TimelineView turnActive activeTurnStartedAt={turnStart} items={[...baseItems, untimedNote]} />,
    );
    const togglesBefore = screen.getAllByTestId("turn-toggle");
    expect(togglesBefore[0]?.textContent).toBe("Worked for 1m");
    expect(togglesBefore[1]?.textContent).toBe("Working for 2s");

    const block2Start = new Date(now - 500).toISOString();
    rerender(
      <TimelineView
        turnActive
        activeTurnStartedAt={turnStart}
        items={[
          ...baseItems,
          untimedNote,
          makeItem({ item_id: "4.0", kind: "reasoning", payload: "step 2", turn_id: "t", partial: true, started_at: block2Start, ended_at: null }),
        ]}
      />,
    );
    const togglesAfter = screen.getAllByTestId("turn-toggle");
    expect(togglesAfter[0]?.textContent).toBe("Worked for 1m");
    expect(togglesAfter[1]?.textContent).toBe("Working for 2s");
  });

  it.each([
    { hasTurnStart: true, hasInputEnd: true, label: "Working for 3s" },
    { hasTurnStart: true, hasInputEnd: false, label: "Working for 3s" },
    { hasTurnStart: false, hasInputEnd: true, label: "Working for 3s" },
  ])("counts an empty work block from a message that arrived during the turn (%j)", ({ hasTurnStart, hasInputEnd, label }) => {
    const now = Date.now();
    const turnStart = new Date(now - 5 * 60_000).toISOString();
    const steerAt = new Date(now - 3_000).toISOString();
    render(
      <TimelineView
        turnActive
        activeTurnStartedAt={hasTurnStart ? turnStart : null}
        items={[
          makeItem({ item_id: "1.0", kind: "reasoning", payload: "step 1", started_at: turnStart, ended_at: new Date(now - 4 * 60_000).toISOString() }),
          makeItem({ item_id: "2.0", kind: "user_message", source: "user", payload: "also check tests", started_at: steerAt, ended_at: hasInputEnd ? steerAt : null }),
        ]}
      />,
    );
    expect(screen.getByTestId("pending-live-activity-window").textContent).toBe(label);
  });
});

describe("streamingParseIntervalMs (adaptive stream-parse window, user report 2026-09-06)", () => {
  it("widens one SSE window per 2400 bytes", () => {
    expect(streamingParseIntervalMs(2401)).toBe(80);
    expect(streamingParseIntervalMs(4800)).toBe(80);
    expect(streamingParseIntervalMs(4801)).toBe(120);
    expect(streamingParseIntervalMs(20_000)).toBe(360);
  });
});

describe("TimelineView expanded work block height", () => {

  it("keeps an opened trailing turn expanded at natural height once it becomes historical", () => {
    const work = [makeItem({ item_id: "1.0", kind: "reasoning", payload: "Thought" })];
    const { container, rerender } = render(<TimelineView items={work} />);
    const header = screen.getByTestId("turn-toggle");
    fireEvent.click(header);
    expect(container.querySelectorAll("[data-virtual-row]")).toHaveLength(1);
    rerender(<TimelineView items={[...work, makeItem({ item_id: "2.0", kind: "assistant_message", payload: "Done" })]} />);
    expect(screen.getByTestId("turn-toggle")).toBe(header);
    expect(header.getAttribute("aria-expanded")).toBe("true");
    expect(screen.queryByTestId("turn-scroll-viewport")).toBeNull();
    expect(container.querySelectorAll("[data-virtual-row]")).toHaveLength(1);
  });

  it("collapses a stuck tail header to the natural end and follows new messages until the reader scrolls up", () => {
    const heights: Record<string, number> = { "1.0": 1000, "3.0": 300 };
    const layout = timelineLayout({ rowHeight: (row) => heights[row.dataset.itemId ?? ""] ?? 300 });
    const work = [
      makeItem({ item_id: "1.0", kind: "assistant_message", payload: "Reply" }),
      makeItem({ item_id: "2.0", kind: "reasoning", payload: "thinking" }),
      makeItem({ item_id: "2.1", kind: "tool_call", payload: "code" }),
      makeItem({ item_id: "2.2", kind: "tool_call_output", payload: "output" }),
    ];
    const view = render(<TimelineView items={work} />);
    layout.resize();
    const toggle = screen.getByTestId("turn-toggle");
    fireEvent.click(toggle);
    layout.scrollTo(1200);
    expect(layout.rowTop("2.0")).toBeLessThan(0);
    const header = toggle.closest<HTMLElement>("[data-turn-header]")!;
    const prevDescriptor = Object.getOwnPropertyDescriptor(header, "getBoundingClientRect");
    Object.defineProperty(header, "getBoundingClientRect", {
      configurable: true,
      value: () => DOMRect.fromRect({ y: BAR_HEIGHT_PX, height: 40 }),
    });
    fireEvent.click(toggle);
    if (prevDescriptor) Object.defineProperty(header, "getBoundingClientRect", prevDescriptor);
    else Reflect.deleteProperty(header, "getBoundingClientRect");
    layout.resize();

    expect(toggle.getAttribute("aria-expanded")).toBe("false");
    expect(layout.viewport().querySelector("[data-timeline-reserve]")).toBeNull();
    expect(layout.naturalEnd()).toBe(540);
    expect(layout.max()).toBe(layout.naturalEnd());
    expect(layout.top()).toBe(layout.naturalEnd());
    expect(screen.queryByTestId("scroll-to-bottom")).toBeNull();

    const withReply = [...work, makeItem({ item_id: "3.0", kind: "assistant_message", payload: "Done", partial: true })];
    view.rerender(<TimelineView items={withReply} />);
    expect(layout.top()).toBeGreaterThan(540);
    expect(layout.top()).toBe(layout.naturalEnd());

    const beforeStream = layout.top();
    heights["3.0"] = 550;
    layout.resize();
    expect(layout.top()).toBe(beforeStream + 250);
    expect(layout.top()).toBe(layout.naturalEnd());

    const readingTop = layout.top() - 80;
    layout.scrollTo(readingTop);
    view.rerender(<TimelineView items={[...withReply, makeItem({ item_id: "4.0", kind: "assistant_message", payload: "Next reply" })]} />);
    expect(layout.top()).toBe(readingTop);
  });

  it.each([false, true])("keeps manual expansion of a bottom work block at the clicked offset (active: %s)", (turnActive) => {
    const layout = timelineLayout({ rowHeight: (row) => row.dataset.itemId === "1.0" ? 1000 : 300 });
    const work = [
      makeItem({ item_id: "1.0", kind: "assistant_message", payload: "Reply" }),
      makeItem({ item_id: "2.0", kind: "reasoning", payload: "thinking" }),
      makeItem({ item_id: "2.1", kind: "tool_call", payload: "code" }),
    ];
    render(<TimelineView items={work} turnActive={turnActive} />);
    layout.resize();
    const toggle = screen.getByTestId("turn-toggle");
    expect(toggle.getAttribute("aria-expanded")).toBe("false");
    expect(layout.top()).toBe(layout.naturalEnd());
    const offset = layout.rowTop("2.0");

    fireEvent.click(toggle);
    layout.resize();
    expect(toggle.getAttribute("aria-expanded")).toBe("true");
    expect(layout.rowTop("2.0")).toBe(offset);
    expect(layout.top()).toBeLessThan(layout.naturalEnd());
    expect(layout.max()).toBe(layout.naturalEnd());
  });

  it("collapses a stuck header in history at the clicked offset", () => {
    const layout = timelineLayout({ rowHeight: 400 });
    render(<TimelineView items={[
      makeItem({ item_id: "0.0", kind: "assistant_message", payload: "Earlier reply" }),
      makeItem({ item_id: "1.0", kind: "reasoning", payload: "thinking" }),
      makeItem({ item_id: "1.1", kind: "tool_call", payload: "code" }),
      makeItem({ item_id: "1.2", kind: "tool_call_output", payload: "output" }),
      makeItem({ item_id: "2.0", kind: "assistant_message", payload: "Later reply" }),
      makeItem({ item_id: "3.0", kind: "assistant_message", payload: "Latest reply" }),
    ]} />);
    layout.resize();
    const toggle = screen.getByTestId("turn-toggle");
    fireEvent.click(toggle);
    layout.scrollTo(750);
    // meiva:note
    // The layout model has no sticky positioning, so the stuck header's box is given directly.
    expect(layout.rowTop("1.0")).toBeLessThan(0);
    const header = toggle.closest<HTMLElement>("[data-turn-header]")!;
    const prevDescriptor = Object.getOwnPropertyDescriptor(header, "getBoundingClientRect");
    Object.defineProperty(header, "getBoundingClientRect", {
      configurable: true,
      value: () => DOMRect.fromRect({ y: BAR_HEIGHT_PX + BAR_STICKY_TOP_GAP_PX, height: 40 }),
    });
    fireEvent.click(toggle);
    if (prevDescriptor) Object.defineProperty(header, "getBoundingClientRect", prevDescriptor);
    else Reflect.deleteProperty(header, "getBoundingClientRect");
    layout.resize();

    expect(toggle.getAttribute("aria-expanded")).toBe("false");
    expect(layout.rowTop("1.0")).toBe(BAR_HEIGHT_PX + BAR_STICKY_TOP_GAP_PX);
    expect(layout.viewport().querySelector("[data-timeline-reserve]")).toBeNull();
    expect(layout.max()).toBe(layout.naturalEnd());
    expect(layout.top()).toBeLessThan(layout.naturalEnd());
  });
});

describe("TimelineView header scrolling scope", () => {
  const items = [
    makeItem({ item_id: "1.0", kind: "user_message", source: "user", payload: "Human message" }),
    makeItem({ item_id: "2.0", kind: "reasoning", payload: "Thinking body" }),
    makeItem({ item_id: "2.1", kind: "tool_call", payload: "print('result')" }),
    makeItem({ item_id: "2.2", kind: "tool_call_output", payload: "result" }),
    makeItem({ item_id: "3.0", kind: "assistant_message", payload: "Agent reply" }),
  ];
  it.each([
    ["Step 4", true],
    ["A passage that has been removed", false],
  ])("opens a quote for %j below the 100px sticky header on a 390px timeline", (text, matches) => {
    const browser = fakeBrowser();
    let headerHeight = 100;
    const layout = timelineLayout({
      rowHeight: 100,
      height: (node) => node.hasAttribute("data-turn-header") ? headerHeight : undefined,
    });
    const work = Array.from({ length: 15 }, (_, index) => ({
      ...makeItem({ item_id: `2.${index}`, kind: "reasoning", payload: `Step ${index}` }),
      inbound_id: 100 + index,
    }));
    const { container } = render(<div style={{ width: 390 }}><TimelineView threadKey="42" items={[
      ...work,
      makeItem({ item_id: "3.0", kind: "assistant_message", payload: "Ready" }),
      { ...makeItem({ item_id: "4.0", kind: "user_message", source: "user", payload: "Question" }), quote: {
        source_agent_id: 42, source_item_id: "2.4", source_inbound_id: 104, author: "Agent", created_at: "", text,
      } },
    ]} /></div>, { browser });
    fireEvent.click(screen.getByRole("button", { name: /jump to message/i }));
    const target = container.querySelector('.timeline-item[data-item-id="2.4"]');
    expect(browser.actions.highlighted).toHaveLength(1);
    expect(browser.actions.highlighted[0]?.target).toBe(target);
    expect(browser.actions.highlighted[0]?.ranges?.map(String)).toEqual(matches ? ["Step 4"] : []);
    expect(screen.getByTestId("turn-toggle").getAttribute("aria-expanded")).toBe("true");
    expect(layout.rowTop("2.4")).toBe(BAR_HEIGHT_PX + 12 + BAR_STICKY_TOP_GAP_PX + 100);
    headerHeight = 76;
    layout.resize();
    expect(layout.rowTop("2.4")).toBe(BAR_HEIGHT_PX + 12 + BAR_STICKY_TOP_GAP_PX + 76);
  });

  it("collapses an expanded work block at the current reading position", () => {
    const layout = timelineLayout({ rowHeight: (row) => row.dataset.itemId === "3.0" ? 800 : 300 });
    render(<TimelineView items={items} />);
    layout.resize();
    fireEvent.click(screen.getByTestId("turn-toggle"));
    expect(screen.getByTestId("turn-toggle").getAttribute("aria-expanded")).toBe("true");
    layout.scrollTo(300);
    const headerTop = layout.rowTop("2.0");
    expect(headerTop).toBeGreaterThan(BAR_HEIGHT_PX);
    fireEvent.click(screen.getByTestId("turn-toggle"));
    expect(screen.getByTestId("turn-toggle").getAttribute("aria-expanded")).toBe("false");
    expect(layout.top()).toBe(300);
    expect(layout.rowTop("2.0")).toBe(headerTop);
    expect(screen.getByText("Human message")).toBeDefined();
    expect(screen.getByText("Agent reply")).toBeDefined();
  });
});

describe("work blocks split by replies", () => {
  const heights: Record<string, number> = {
    "0.0": 36,
    "2.0": 2336,
    "4.0": 2236,
    "6.0": 1000,
  };
  const baseItems = [
    makeItem({ item_id: "0.0", kind: "user_message", source: "user", payload: "initial prompt" }),
    makeItem({ item_id: "1.0", kind: "reasoning", payload: "work run 1" }),
    makeItem({ item_id: "2.0", kind: "assistant_message", payload: "public reply 1" }),
    makeItem({ item_id: "3.0", kind: "reasoning", payload: "work run 2" }),
    makeItem({ item_id: "4.0", kind: "assistant_message", payload: "public reply 2" }),
    makeItem({ item_id: "5.0", kind: "reasoning", payload: "work run 3" }),
    makeItem({ item_id: "6.0", kind: "assistant_message", payload: "public reply 3" }),
  ];

  it("does not teleport scrollTop back to TurnBlock #1 when anchored on TurnBlock #2 across commit and ResizeObserver", () => {
    const layout = timelineLayout({
      viewportHeight: 600,
      rowHeight: (row) => heights[row.dataset.itemId ?? ""] ?? 80,
    });
    const { container, rerender } = render(<TimelineView items={baseItems} turnActive />);
    layout.resize();

    const turns = Array.from(container.querySelectorAll<HTMLElement>("[data-turn-id]"));
    expect(turns).toHaveLength(3);
    expect(turns.map((el) => layout.top() + el.getBoundingClientRect().top)).toEqual([100, 2500, 4800]);

    layout.scrollTo(2450);
    expect(layout.top()).toBe(2450);

    rerender(<TimelineView items={[
      ...baseItems,
      makeItem({ item_id: "6.1", kind: "assistant_message", payload: "streaming follow-up", partial: true }),
    ]} turnActive />);
    layout.resize();

    expect(layout.top()).toBe(2450);
  });

  it("keeps scrollTop anchored on TurnBlock #2 when toggling TurnBlock #2", () => {
    const layout = timelineLayout({
      viewportHeight: 600,
      rowHeight: (row) => heights[row.dataset.itemId ?? ""] ?? 80,
    });
    const { container } = render(<TimelineView items={baseItems} turnActive />);
    layout.resize();

    const turns = Array.from(container.querySelectorAll<HTMLElement>("[data-turn-id]"));
    expect(turns).toHaveLength(3);
    expect(turns.map((el) => layout.top() + el.getBoundingClientRect().top)).toEqual([100, 2500, 4800]);

    layout.scrollTo(2450);
    expect(layout.top()).toBe(2450);

    const toggles = screen.getAllByTestId("turn-toggle");
    expect(toggles).toHaveLength(3);
    fireEvent.click(toggles[1]);
    layout.resize();

    expect(toggles[1].getAttribute("aria-expanded")).toBe("true");
    expect(layout.top()).toBe(2450);
  });
});
