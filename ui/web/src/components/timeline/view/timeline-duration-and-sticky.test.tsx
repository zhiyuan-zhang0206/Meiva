import { act, fireEvent, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { agentSource } from "@/lib/format/inbound-source";

import { ChatMarkdownMock, ScrollAreaMock, cleanupTimelineTest, makeItem, render, revealCollapsedCards, setUserSettings, timelineLayout } from "./timeline-test-mock";
vi.mock("@/components/content/markdown", () => ({ ChatMarkdown: ChatMarkdownMock }));
vi.mock("@/components/ui/scroll-area", () => ({ ScrollArea: ScrollAreaMock }));
import { TimelineView } from "..";
import { streamingParseIntervalMs } from "../item";
import { NOTE_TAGS } from "@/lib/contracts/constants-generated";
import { BAR_HEIGHT_PX, BAR_STICKY_TOP_GAP_PX } from "@/lib/layout/layout";
afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  cleanupTimelineTest();
});
describe("detail-block duration display", () => {
  it("swaps Working for the first drawable reply text in the same slot and leaves no Worked row", () => {
    const now = Date.now();
    const sentAt = now - 2_500;
    const sentIso = new Date(sentAt).toISOString();
    const prompt = {
      ...makeItem({ kind: "inbound_chat", source: "user", item_id: "1.0", payload: "hello", created_at: sentIso }),
      browser_send_id: "web-send:chat",
    };
    const reply = (payload: string) => ({ ...makeItem({ kind: "agent_chat", item_id: "2.0", payload }), partial: true });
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

    render(<TimelineView items={[prompt, makeItem({ kind: "agent_chat", item_id: "3.0", payload: "---" })]} />);
    expect(document.querySelector('[data-item-id="3.0"]')).not.toBeNull();
  });

  it("hands an external harness's live reply to its transcript row inside the same slot", () => {
    const sentAt = Date.now() - 2_000;
    const prompt = {
      ...makeItem({ kind: "inbound_chat", source: "user", item_id: "h10.0", payload: "hi", created_at: new Date(sentAt).toISOString() }),
      browser_send_id: "web-send:ext",
    };
    const live = { ...makeItem({ kind: "agent_chat", item_id: "live.turn-1.n0", payload: "Hel" }), partial: true };
    const { rerender } = render(<TimelineView items={[prompt]} turnActive />);
    const slot = screen.getByTestId("pending-live-activity-window").closest("[data-virtual-group]");
    rerender(<TimelineView items={[prompt, { ...live, payload: " " }]} turnActive />);
    expect(screen.getByTestId("pending-live-activity-window").closest("[data-virtual-group]")).toBe(slot);

    rerender(<TimelineView items={[prompt, live]} turnActive />);
    expect(screen.queryByTestId("pending-live-activity-window")).toBeNull();
    expect(document.querySelector('[data-item-id="live.turn-1.n0"]')?.closest("[data-virtual-group]")).toBe(slot);

    const committed = makeItem({ kind: "agent_chat", item_id: "h11.0", payload: "Hello there" });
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
      ...makeItem({ kind: "inbound_chat", source: "user", item_id: "63.0", payload: "first", created_at: new Date(sentAt1).toISOString() }),
      browser_send_id: "web-send:first",
    };
    const reply1 = makeItem({ kind: "agent_chat", item_id: "64.1", payload: "Reply 1" });
    const second = {
      ...makeItem({ kind: "inbound_chat", source: "user", item_id: "65.0", payload: "second", created_at: sentIso2 }),
      browser_send_id: "web-send:second",
    };
    const keepalive = { ...makeItem({ kind: "agent_reasoning", item_id: "66.0", payload: "" }), llmWaiting: true, partial: true };
    const reply2 = makeItem({ kind: "agent_chat", item_id: "66.1", payload: "Reply 2" });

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
      ...makeItem({ kind: "inbound_chat", source: "user", item_id: "5.0", payload: "cancelled earlier", created_at: new Date(oldAt).toISOString() }),
      browser_send_id: "web-send:old",
    };
    const fresh = {
      ...makeItem({ kind: "inbound_chat", source: "user", item_id: "6.0", payload: "new prompt", created_at: newIso }),
      browser_send_id: "web-send:new",
    };

    const { rerender } = render(<TimelineView items={[historical, fresh]} turnActive activeTurnStartedAt={newIso} />);
    expect(screen.getByTestId("pending-live-activity-window").textContent).toContain("Working for 2s");

    const hb = makeItem({ kind: "agent_reasoning", item_id: "7.0", payload: "heartbeat step", started_at: newIso, ended_at: null });
    rerender(<TimelineView items={[historical, hb]} turnActive activeTurnStartedAt={newIso} />);
    expect(screen.getByTestId("turn-toggle").textContent).toContain("Working for 2s");
  });

  it("keeps an expandable Worked row when observable detail precedes the reply, live or committed together", () => {
    const sentAt = Date.now() - 2_000;
    const sentIso = new Date(sentAt).toISOString();
    const prompt = {
      ...makeItem({ kind: "inbound_chat", source: "user", item_id: "h1.0", payload: "hi", created_at: sentIso }),
      browser_send_id: "web-send:detail",
    };
    const thought = makeItem({ kind: "agent_reasoning", item_id: "h2.0", payload: "public thought", started_at: sentIso, ended_at: new Date(sentAt + 900).toISOString() });
    const answer = makeItem({ kind: "agent_chat", item_id: "h3.0", payload: "Answer" });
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
      ...makeItem({ kind: "inbound_chat", source: "user", item_id: "42.0", payload: "hi", created_at: sentIso }),
      browser_send_id: "web-send:sysnote",
    };
    const note = makeItem({ kind: "system_marker", source: "skill_recall", item_id: "43.0", payload: "Loaded skill", started_at: sentIso, ended_at: sentIso });
    const partialReply = { ...makeItem({ kind: "agent_chat", item_id: "44.1", payload: "READY" }), partial: true };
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

  it("keeps the same Work group when public reasoning replaces the wait, then settles Worked from first started_at to last ended_at", () => {
    const sentAt = Date.now() - 3_000;
    const sentIso = new Date(sentAt).toISOString();
    const outbound = {
      ...makeItem({ kind: "inbound_chat", source: "user", item_id: "1.0", payload: "hello", created_at: sentIso }),
      browser_send_id: "web-send:chat",
    };
    const { rerender } = render(<TimelineView items={[outbound]} turnActive activeTurnStartedAt={sentIso} />);
    const work = screen.getByTestId("pending-live-activity-window").closest("[data-turn-id]");
    const reasoning = makeItem({
      kind: "agent_reasoning",
      item_id: "2.0",
      payload: "public reasoning",
      started_at: new Date(sentAt + 2_000).toISOString(),
      ended_at: null,
    });
    rerender(<TimelineView items={[outbound, reasoning]} turnActive activeTurnStartedAt={sentIso} />);
    expect(screen.getByTestId("turn-toggle").closest("[data-turn-id]")).toBe(work);
    expect(screen.getByTestId("turn-toggle").textContent).toContain("Working for 1s");
    expect(screen.queryByTestId("pending-live-activity-window")).toBeNull();
    fireEvent.click(screen.getByTestId("turn-toggle"));
    expect(screen.getByTestId("card-toggle")).toBeTruthy();

    const measured = { ...reasoning, ended_at: new Date(sentAt + 6_000).toISOString() };
    const code = makeItem({
      kind: "agent_code",
      item_id: "2.1",
      payload: "tool code",
      started_at: new Date(sentAt + 6_000).toISOString(),
      ended_at: new Date(sentAt + 8_000).toISOString(),
    });
    const result = makeItem({
      kind: "code_output",
      item_id: "3.0",
      payload: "done",
      started_at: new Date(sentAt + 8_000).toISOString(),
      ended_at: new Date(sentAt + 12_000).toISOString(),
    });
    const answer = makeItem({
      kind: "agent_chat",
      item_id: "4.0",
      payload: "answer",
      started_at: new Date(sentAt + 12_000).toISOString(),
      ended_at: new Date(sentAt + 16_000).toISOString(),
    });
    rerender(<TimelineView items={[outbound, measured, code, result, answer]} />);
    const settled = screen.getByTestId("turn-toggle");
    expect(settled.closest("[data-turn-id]")).toBe(work);
    expect(settled.textContent).toContain("Worked for 10s");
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
            kind: "system_marker",
            source: "harness_switch",
            payload: "Switched harness: antigravity -> claude_code (claude-sonnet-5-5)",
            started_at: iso(-22 * 3_600_000),
            ended_at: iso(-22 * 3_600_000),
          }),
          makeItem({ item_id: "e1.1.0", kind: "agent_reasoning", payload: "x", started_at: iso(0), ended_at: iso(3_000) }),
          makeItem({ item_id: "e1.1.1", kind: "agent_code", source: "Bash", payload: "ls", started_at: iso(3_000), ended_at: iso(3_300) }),
          makeItem({ item_id: "e1.1.2", kind: "code_output", payload: "ok", started_at: iso(3_300), ended_at: iso(4_000) }),
          makeItem({ item_id: "e1.1.3", kind: "agent_chat", payload: "done" }),
        ]}
      />,
    );
    expect(screen.getByTestId("turn-toggle").textContent).toContain("Worked for 4s");
  });

  const runToggle = () => screen.getByTestId("turn-toggle");
  it("streaming code block inside the active last turn shows a live 'Writing tool call for'", () => {
    setUserSettings({ "display.expand_working_block": true });
    render(
      <TimelineView
        turnActive
        streamingCode
        items={[
          makeItem({ item_id: "1.0", kind: "agent_chat", payload: "on it" }),
          makeItem({
            item_id: "2.0",
            kind: "agent_code",
            payload: "x = 1",
            partial: true,
            started_at: new Date(Date.now() - 3_000).toISOString(),
            ended_at: null,
          }),
        ]}
      />,
    );
    expect(runToggle().getAttribute("aria-expanded")).toBe("true");
    expect(screen.getByText(/Writing tool call for/)).toBeTruthy();
  });
  it("active last turn header shows the unified 'Working' header and no inner scrollport", () => {
    setUserSettings({ "display.expand_working_block": true });
    const { container } = render(
      <TimelineView
        turnActive
        items={[
          makeItem({ item_id: "1.0", kind: "agent_reasoning", payload: "hmm", started_at: new Date(Date.now() - 2_000).toISOString(), ended_at: null }),
        ]}
      />,
    );
    expect(container.querySelector('[data-live-activity-window="true"]')).not.toBeNull();
    expect(screen.queryByTestId("activity-scroll-viewport")).toBeNull();
    expect(runToggle().textContent).toContain("Working for");
    expect(runToggle().closest("[data-turn-header]")?.textContent).toContain("1 turn");
  });
  it.each([
    ["model keepalive", { llmWaiting: true, partial: true }],
    ["empty reasoning start", { partial: true, started_at: new Date(Date.now() - 2_000).toISOString(), ended_at: null }],
  ])("shows a %s as an inline status until there are steps to expand", (_label, placeholder) => {
    setUserSettings({ "display.expand_working_block": true });
    render(
      <TimelineView
        turnActive
        activeTurnStartedAt={new Date(Date.now() - 2_000).toISOString()}
        items={[
          makeItem({ item_id: "1.0", kind: "inbound_chat", source: "user", payload: "hello" }),
          makeItem({
            item_id: "2.0",
            kind: "agent_reasoning",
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
  it("a system-only active turn below 1s renders 'Working for 1s'", () => {
    const nowIso = new Date().toISOString();
    render(
      <TimelineView
        turnActive
        items={[
          makeItem({
            item_id: "1.0",
            kind: "inbound_chat",
            source: "schedule:1",
            payload: "wake",
            started_at: nowIso,
            ended_at: nowIso,
          }),
        ]}
      />,
    );
    expect(runToggle().textContent).toContain("Working for 1s");
  });
  it("completed single-code-block turn shows 'Worked for' and the rounds count", () => {
    const t0 = Date.parse("2026-12-04T05:00:00.000Z");
    render(
      <TimelineView
        items={[
          makeItem({ item_id: "1.0", kind: "agent_chat", payload: "hi" }),
          makeItem({
            item_id: "2.0",
            kind: "agent_code",
            payload: "x = 1",
            started_at: new Date(t0).toISOString(),
            ended_at: new Date(t0 + 5_000).toISOString(),
          }),
          makeItem({ item_id: "3.0", kind: "agent_chat", payload: "done" }),
        ]}
      />,
    );
    const header = runToggle();
    expect(header.textContent).toBe("Worked for 5s");
    fireEvent.click(header);
    expect(screen.getByText("1 turn")).toBeTruthy();
  });
  it("system-note-only turn has a Context label and reveals its note count on expansion", () => {
    render(
      <TimelineView
        items={[
          makeItem({ item_id: "1.0", kind: "agent_chat", payload: "hi" }),
          makeItem({ item_id: "2.0", kind: "system_marker", source: "sdk_hint", payload: "note text" }),
          makeItem({ item_id: "3.0", kind: "agent_chat", payload: "done" }),
        ]}
      />,
    );
    const header = runToggle();
    expect(header.textContent).toBe("Context");
    fireEvent.click(header);
    expect(screen.getByText("1 system note")).toBeTruthy();
  });
  it("completed work turn without server timestamps shows plain Worked while detail chip keeps plain Thinking", () => {
    render(
      <TimelineView
        items={[
          makeItem({ item_id: "1.0", kind: "agent_chat", payload: "hi" }),
          makeItem({
            item_id: "2.0",
            kind: "agent_reasoning",
            payload: "quick thought",
            created_at: new Date(Date.now() - 112_000).toISOString(),
          }),
          makeItem({ item_id: "3.0", kind: "agent_chat", payload: "done" }),
        ]}
      />,
    );
    const header = runToggle();
    expect(header.textContent).toBe("Worked");
    expect(screen.queryByRole("img")).toBeNull();
    fireEvent.click(header);
    expect(screen.getByTestId("card-toggle").textContent).toBe("Thinking");
    expect(screen.getByTestId("card-toggle").textContent).not.toContain("Thinking for");
  });
  it("shows Worked for 1s for sub-second server-stamped agent_reasoning + hidden agent_chat", () => {
    const start = "2026-11-22T04:08:02.000Z";
    const end = "2026-11-22T04:08:02.400Z";
    render(
      <TimelineView
        items={[
          makeItem({ item_id: "1.0", kind: "agent_chat", payload: "hi" }),
          makeItem({ item_id: "2.0", kind: "agent_reasoning", payload: "thought", started_at: start, ended_at: end }),
          makeItem({ item_id: "2.1", kind: "agent_chat", user_facing: false, payload: "internal", started_at: end, ended_at: end }),
          makeItem({ item_id: "3.0", kind: "agent_chat", payload: "done" }),
        ]}
      />,
    );
    expect(runToggle().textContent).toBe("Worked for 1s");
  });
  it("live and settled headers share the work block's wall-clock span from its first item", () => {
    const now = Date.now();
    const startIso = new Date(now - 6 * 60_000).toISOString();
    const endIso = new Date(now).toISOString();
    const items = [
      makeItem({ item_id: "1.0", kind: "agent_chat", payload: "hi" }),
      makeItem({
        item_id: "2.0",
        kind: "inbound_chat",
        source: "schedule:1",
        payload: "wake",
        started_at: startIso,
        ended_at: startIso,
      }),
      makeItem({
        item_id: "3.0",
        kind: "agent_code",
        payload: "x = 1",
        started_at: new Date(now - 17_000).toISOString(),
        ended_at: endIso,
      }),
    ];
    const { container, rerender } = render(<TimelineView turnActive items={items} />);
    expect(runToggle().textContent).toContain("Working for 6m");
    rerender(<TimelineView items={items} />);
    expect(container.querySelector('[data-live-activity-window="true"]')).toBeNull();
    expect(runToggle().textContent).toContain("Worked for 6m");
  });
  it("measures continuous wall-clock time across multi-turn work blocks without visible replies (definition A)", () => {
    const MIN = 60_000;
    const now = Date.now();
    const base = now - 73 * MIN;
    const iso = (offsetMs: number) => new Date(base + offsetMs).toISOString();
    const liveItems = [
      makeItem({ item_id: "1.0", kind: "agent_chat", payload: "hi" }),
      makeItem({ item_id: "2.0", kind: "agent_code", payload: "x = 1", started_at: iso(0), ended_at: iso(1 * MIN) }),
      makeItem({ item_id: "3.0", kind: "code_output", payload: "ok", started_at: iso(1 * MIN), ended_at: iso(10 * MIN) }),
      makeItem({ item_id: "4.0", kind: "inbound_chat", source: "agent:228", payload: "next", started_at: iso(70 * MIN), ended_at: iso(70 * MIN) }),
      makeItem({ item_id: "5.0", kind: "agent_code", payload: "y = 2", started_at: iso(70 * MIN), ended_at: null }),
    ];
    const { rerender } = render(<TimelineView turnActive items={liveItems} />);
    expect(runToggle().textContent).toContain("Working for 73m");

    const settledItems = [
      ...liveItems.slice(0, -1),
      makeItem({ item_id: "5.0", kind: "agent_code", payload: "y = 2", started_at: iso(70 * MIN), ended_at: iso(71 * MIN) }),
      makeItem({ item_id: "6.0", kind: "code_output", payload: "done", started_at: iso(71 * MIN), ended_at: iso(80 * MIN) }),
    ];
    rerender(<TimelineView items={settledItems} />);
    expect(runToggle().textContent).toContain("Worked for 80m");
  });
  it("live timer uses first item's started_at even as subsequent blocks start streaming", () => {
    setUserSettings({ "display.expand_working_block": true });
    const now = Date.now();
    render(
      <TimelineView
        turnActive
        items={[
          makeItem({ item_id: "1.0", kind: "agent_chat", payload: "hi" }),
          makeItem({
            item_id: "2.0",
            kind: "agent_reasoning",
            payload: "hmm",
            started_at: new Date(now - 13_000).toISOString(),
            ended_at: new Date(now - 3_000).toISOString(),
          }),
          makeItem({
            item_id: "3.0",
            kind: "agent_code",
            payload: "x = 1",
            started_at: new Date(now - 3_000).toISOString(),
            ended_at: null,
          }),
        ]}
      />,
    );
    const toggle = runToggle();
    expect(toggle.textContent).toContain("Working for 13s");
    expect(toggle.closest("[data-turn-header]")?.textContent).toContain("1 turn");
  });
  it("shows plain Working without fabricating a local timer when neither block start nor activeTurnStartedAt is present", () => {
    render(
      <TimelineView
        turnActive
        items={[
          makeItem({ item_id: "1.0", kind: "agent_chat", payload: "hi" }),
          makeItem({
            item_id: "2.0",
            kind: "agent_reasoning",
            payload: "hmm",
            created_at: null,
          }),
        ]}
      />,
    );
    expect(runToggle().textContent).toBe("Working");
  });
  it("renders PendingLiveActivityWindow using server activeTurnStartedAt right after a human message", () => {
    const nowIso = new Date().toISOString();
    render(
      <TimelineView
        turnActive
        activeTurnStartedAt={nowIso}
        items={[
          makeItem({
            item_id: "1.0",
            kind: "inbound_chat",
            source: "user",
            payload: "do it",
            created_at: nowIso,
          }),
        ]}
      />,
    );
    const pending = screen.getByTestId("pending-live-activity-window");
    expect(pending.textContent).toBe("Working for 1s");
    expect(pending.querySelector("[data-testid=working-ring]")).toBeTruthy();
    expect(pending.querySelector(".animate-spin")).toBeNull();
  });

  it("anchors an empty work block after a mid-turn visible reply to max(active_turn_started_at, last_ended_at) (spec section 6)", () => {
    const now = Date.now();
    const turnStart = new Date(now - 12 * 60_000).toISOString();
    const block1End = new Date(now - 11 * 60_000).toISOString();
    const replyEnd = new Date(now - 2_000).toISOString();
    const baseItems = [
      makeItem({ item_id: "1.0", kind: "inbound_chat", source: "user", payload: "go", started_at: turnStart, ended_at: turnStart }),
      makeItem({ item_id: "2.0", kind: "agent_reasoning", payload: "step 1", started_at: turnStart, ended_at: block1End }),
      makeItem({ item_id: "3.0", kind: "agent_chat", payload: "progress update", started_at: block1End, ended_at: replyEnd }),
    ];
    const untimedNote = makeItem({ item_id: "3.5", kind: "system_marker", source: "sdk_hint", payload: "continuing" });
    const { rerender } = render(
      <TimelineView turnActive activeTurnStartedAt={turnStart} items={[...baseItems, untimedNote]} />,
    );
    const togglesBefore = screen.getAllByTestId("turn-toggle");
    expect(togglesBefore[0]?.textContent).toBe("Worked for 1m");
    expect(togglesBefore[1]?.textContent).toBe("Working for 2s");

    const block2Start = new Date(now - 2_000).toISOString();
    rerender(
      <TimelineView
        turnActive
        activeTurnStartedAt={turnStart}
        items={[
          ...baseItems,
          untimedNote,
          makeItem({ item_id: "4.0", kind: "agent_reasoning", payload: "step 2", partial: true, started_at: block2Start, ended_at: null }),
        ]}
      />,
    );
    const togglesAfter = screen.getAllByTestId("turn-toggle");
    expect(togglesAfter[0]?.textContent).toBe("Worked for 1m");
    expect(togglesAfter[1]?.textContent).toBe("Working for 2s");
  });

  it.each([
    { hasTurnStart: true, hasInputEnd: true },
    { hasTurnStart: false, hasInputEnd: true },
    { hasTurnStart: false, hasInputEnd: false },
  ])("uses the last input timestamp for an empty work block (%j)", ({ hasTurnStart, hasInputEnd }) => {
    const now = Date.now();
    const turnStart = new Date(now - 5 * 60_000).toISOString();
    const steerAt = new Date(now - 3_000).toISOString();
    render(
      <TimelineView
        turnActive
        activeTurnStartedAt={hasTurnStart ? turnStart : null}
        items={[
          makeItem({ item_id: "1.0", kind: "agent_reasoning", payload: "step 1", started_at: turnStart, ended_at: new Date(now - 4 * 60_000).toISOString() }),
          makeItem({ item_id: "2.0", kind: "inbound_chat", source: "user", payload: "also check tests", started_at: steerAt, ended_at: hasInputEnd ? steerAt : null }),
        ]}
      />,
    );
    expect(screen.getByTestId("pending-live-activity-window").textContent).toBe("Working for 3s");
  });
  it("includes invisible turn boundaries in the worked duration across the opening input", () => {
    const start = "2026-12-04T05:00:00.000Z";
    const reasonStart = "2026-12-04T05:00:02.000Z";
    const reasonEnd = "2026-12-04T05:00:05.000Z";
    const end = "2026-12-04T05:00:09.000Z";
    const items = [
      makeItem({ item_id: "1.0", kind: "system_marker", payload: "", show_timestamp: false, runtimeTurnBoundary: "turn_opened", started_at: start, ended_at: start }),
      makeItem({ item_id: "2.0", kind: "inbound_chat", source: "user", payload: "start", started_at: start, ended_at: start }),
      makeItem({ item_id: "3.0", kind: "agent_reasoning", payload: "thinking", started_at: reasonStart, ended_at: reasonEnd }),
      makeItem({ item_id: "4.0", kind: "system_marker", payload: "", show_timestamp: false, runtimeTurnBoundary: "turn_ended", started_at: end, ended_at: end }),
    ];
    const { container, rerender } = render(<TimelineView items={items} />);
    expect(runToggle().textContent).toBe("Worked for 9s");
    fireEvent.click(runToggle());
    expect(container.querySelector('[data-item-id="1.0"], [data-item-id="4.0"]')).toBeNull();
    expect(container.querySelector('[data-item-id="3.0"]')).not.toBeNull();

    rerender(<TimelineView items={[items[0], items[3]]} />);
    expect(screen.queryByTestId("turn-toggle")).toBeNull();
    expect(container.querySelector('[data-item-id="1.0"], [data-item-id="4.0"]')).toBeNull();
  });

  it("ends the work block at its last work item when a visible reply precedes the turn end", () => {
    const start = "2026-12-04T05:00:00.000Z";
    const reasonEnd = "2026-12-04T05:00:04.000Z";
    const end = "2026-12-04T05:00:09.000Z";
    render(<TimelineView items={[
      makeItem({ item_id: "1.0", kind: "system_marker", payload: "", show_timestamp: false, runtimeTurnBoundary: "turn_opened", started_at: start, ended_at: start }),
      makeItem({ item_id: "2.0", kind: "agent_reasoning", payload: "thinking", started_at: start, ended_at: reasonEnd }),
      makeItem({ item_id: "3.0", kind: "agent_chat", payload: "answer", user_facing: true, started_at: reasonEnd, ended_at: end }),
      makeItem({ item_id: "4.0", kind: "system_marker", payload: "", show_timestamp: false, runtimeTurnBoundary: "turn_ended", started_at: end, ended_at: end }),
    ]} />);
    expect(screen.getAllByTestId("turn-toggle").map((heading) => heading.textContent)).toEqual(["Worked for 4s"]);
  });

  it("active last turn stays expanded across streaming commits; collapses when a reply lands below", () => {
    setUserSettings({ "display.expand_working_block": true });
    const base = [
      makeItem({ item_id: "1.0", kind: "agent_chat", payload: "hi" }),
      makeItem({ item_id: "2.0", kind: "agent_reasoning", payload: "hmm" }),
    ];
    const { rerender } = render(<TimelineView turnActive items={base} />);
    expect(runToggle().getAttribute("aria-expanded")).toBe("true");
    rerender(
      <TimelineView
        turnActive
        items={[...base, makeItem({ item_id: "2.1", kind: "agent_code", payload: "x=1" })]}
      />,
    );
    expect(runToggle().getAttribute("aria-expanded")).toBe("true");
    rerender(
      <TimelineView
        turnActive
        items={[
          ...base,
          makeItem({ item_id: "2.1", kind: "agent_code", payload: "x=1" }),
          makeItem({ item_id: "3.0", kind: "agent_chat", payload: "done" }),
        ]}
      />,
    );
    expect(runToggle().getAttribute("aria-expanded")).toBe("false");
  });
});

describe("Marker contract: every NoteTag renders without the red alarm", () => {
  it.each(NOTE_TAGS)("source=%s renders its chip, never the alarm", (source) => {
    render(
      <TimelineView
        items={[
          makeItem({
            kind: "system_marker",
            source,
            payload: "[system] contract-test payload",
          }),
        ]}
      />,
    );
    expect(screen.queryByText(/Unrecognized system_marker/)).toBeNull();
  });
  it("positive control: an unknown source still renders the red alarm", () => {
    render(
      <TimelineView
        items={[
          makeItem({
            kind: "system_marker",
            source: "lifecycle_future_tag",
            payload: "x",
          }),
        ]}
      />,
    );
    revealCollapsedCards();
    expect(screen.getByText(/Unrecognized system_marker/)).toBeTruthy();
  });
});

describe("streamingParseIntervalMs (adaptive stream-parse window, user report 2026-09-06)", () => {
  it("keeps the base 40ms window for short payloads", () => {
    expect(streamingParseIntervalMs(0)).toBe(40);
    expect(streamingParseIntervalMs(100)).toBe(40);
    expect(streamingParseIntervalMs(2400)).toBe(40);
  });
  it("widens one SSE window per 2400 bytes", () => {
    expect(streamingParseIntervalMs(2401)).toBe(80);
    expect(streamingParseIntervalMs(4800)).toBe(80);
    expect(streamingParseIntervalMs(4801)).toBe(120);
    expect(streamingParseIntervalMs(20_000)).toBe(360);
  });
  it("caps at 1000ms — a 300-line block re-parses ~1x/s", () => {
    expect(streamingParseIntervalMs(57_600)).toBe(960);
    expect(streamingParseIntervalMs(60_000)).toBe(1000);
    expect(streamingParseIntervalMs(200_000)).toBe(1000);
  });
});

describe("TimelineView expanded work block height", () => {
  // meiva:note
  // An expanded work block flows at its natural height in the timeline: no
  // inner scrollport, no viewport-relative cap, whatever its position. A
  // finished block is as tall as the work really was and the reader scrolls the
  // timeline itself (user ruling 2026-11-09).
  // meiva:link ui/web/src/docs/frontend-components/timeline-view/deep-collapse.md
  it("keeps historical turns collapsed until opened, then renders them at their natural height", () => {
    const { container } = render(<TimelineView items={[
      makeItem({ item_id: "1.0", kind: "agent_reasoning", payload: "Earlier thought" }),
      makeItem({ item_id: "1.1", kind: "agent_chat", user_facing: false, payload: "Earlier progress" }),
      makeItem({ item_id: "2.0", kind: "agent_chat", payload: "Reply" }),
      makeItem({ item_id: "3.0", kind: "agent_code", payload: "latest()" }),
    ]} />);
    const [historical, trailing] = screen.getAllByTestId("turn-toggle");
    expect(historical.getAttribute("aria-expanded")).toBe("false");
    expect(trailing.getAttribute("aria-expanded")).toBe("false");
    fireEvent.click(historical);
    const earlier = container.querySelector<HTMLElement>('[data-turn-id="1.0"]')!;
    expect(earlier.getAttribute("data-turn-expanded")).toBe("true");
    expect(earlier.querySelector('[data-turn-scroll="true"]')).toBeNull();
    expect(earlier.querySelector('[class*="max-h-"]')).toBeNull();
    expect(screen.getByText("Earlier progress")).toBeTruthy();
    expect(historical.classList).not.toContain("sticky");
    expect(historical.closest("[data-turn-header]")?.classList).toContain("sticky");
    fireEvent.click(trailing);
    expect(trailing.getAttribute("aria-expanded")).toBe("true");
    expect(screen.queryByTestId("turn-scroll-viewport")).toBeNull();
    expect(container.querySelector('[data-turn-id="3.0"]')).not.toBeNull();
    fireEvent.click(historical);
    expect(historical.getAttribute("aria-expanded")).toBe("false");
    expect(historical.closest("[data-turn-header]")?.classList).not.toContain("sticky");
    expect(screen.queryByText("Earlier progress")).toBeNull();
  });

  it("keeps an opened trailing turn expanded at natural height once it becomes historical", () => {
    const work = [makeItem({ item_id: "1.0", kind: "agent_reasoning", payload: "Thought" })];
    const { container, rerender } = render(<TimelineView items={work} />);
    const header = screen.getByTestId("turn-toggle");
    fireEvent.click(header);
    expect(container.querySelectorAll("[data-virtual-row]")).toHaveLength(1);
    rerender(<TimelineView items={[...work, makeItem({ item_id: "2.0", kind: "agent_chat", payload: "Done" })]} />);
    expect(screen.getByTestId("turn-toggle")).toBe(header);
    expect(header.getAttribute("aria-expanded")).toBe("true");
    expect(screen.queryByTestId("turn-scroll-viewport")).toBeNull();
    expect(container.querySelectorAll("[data-virtual-row]")).toHaveLength(1);
  });

  it("renders the expanded trailing work block with a sticky header and no height cap", () => {
    const items = [
      makeItem({ item_id: "1.0", kind: "agent_reasoning", payload: "thinking" }),
      makeItem({ item_id: "1.1", kind: "agent_code", payload: "code" }),
      makeItem({ item_id: "1.2", kind: "code_output", payload: "output" }),
    ];
    const { container } = render(<TimelineView items={items} />);
    const toggle = screen.getByTestId("turn-toggle");
    fireEvent.click(toggle);
    expect(toggle.getAttribute("data-expanded")).toBe("true");
    expect(toggle.classList).not.toContain("sticky");
    expect(toggle.closest("[data-turn-header]")?.classList).toContain("sticky");
    const turn = container.querySelector<HTMLElement>('[data-turn-id="1.0"]')!;
    expect(turn.querySelector('[class*="max-h-"]')).toBeNull();
    expect(container.querySelectorAll("[data-virtual-row]")).toHaveLength(3);
  });

  it("renders a work block under a human message at its natural height too", () => {
    const items = [
      makeItem({ item_id: "0.0", kind: "inbound_chat", payload: "envelope:go", source: "user" }),
      makeItem({ item_id: "1.0", kind: "agent_reasoning", payload: "thinking" }),
      makeItem({ item_id: "1.1", kind: "agent_code", payload: "code" }),
    ];
    const { container } = render(<TimelineView items={items} />);
    fireEvent.click(screen.getByTestId("turn-toggle"));
    const turn = container.querySelector<HTMLElement>('[data-turn-id="1.0"]')!;
    expect(turn.getAttribute("data-turn-expanded")).toBe("true");
    expect(turn.querySelector('[class*="max-h-"]')).toBeNull();
    expect(screen.queryByTestId("turn-scroll-viewport")).toBeNull();
  });

  it("collapses a stuck tail header to the natural end and follows new messages until the reader scrolls up", () => {
    const heights: Record<string, number> = { "1.0": 1000, "3.0": 300 };
    const layout = timelineLayout({ rowHeight: (row) => heights[row.dataset.itemId ?? ""] ?? 300 });
    const work = [
      makeItem({ item_id: "1.0", kind: "agent_chat", payload: "Reply" }),
      makeItem({ item_id: "2.0", kind: "agent_reasoning", payload: "thinking" }),
      makeItem({ item_id: "2.1", kind: "agent_code", payload: "code" }),
      makeItem({ item_id: "2.2", kind: "code_output", payload: "output" }),
    ];
    const view = render(<TimelineView items={work} />);
    layout.resize();
    const toggle = screen.getByTestId("turn-toggle");
    fireEvent.click(toggle);
    layout.scrollTo(1200);
    expect(layout.rowTop("2.0")).toBeLessThan(0);
    const header = toggle.closest<HTMLElement>("[data-turn-header]")!;
    const stuck = vi.spyOn(header, "getBoundingClientRect").mockReturnValue(DOMRect.fromRect({ y: BAR_HEIGHT_PX, height: 40 }));
    fireEvent.click(toggle);
    stuck.mockRestore();
    layout.resize();

    expect(toggle.getAttribute("aria-expanded")).toBe("false");
    expect(layout.viewport().querySelector("[data-timeline-reserve]")).toBeNull();
    expect(layout.naturalEnd()).toBe(540);
    expect(layout.max()).toBe(layout.naturalEnd());
    expect(layout.top()).toBe(layout.naturalEnd());
    expect(screen.queryByTestId("scroll-to-bottom")).toBeNull();

    const withReply = [...work, makeItem({ item_id: "3.0", kind: "agent_chat", payload: "Done", partial: true })];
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
    view.rerender(<TimelineView items={[...withReply, makeItem({ item_id: "4.0", kind: "agent_chat", payload: "Next reply" })]} />);
    expect(layout.top()).toBe(readingTop);
  });

  it.each([false, true])("keeps manual expansion of a bottom work block at the clicked offset (active: %s)", (turnActive) => {
    setUserSettings({ "display.expand_working_block": false });
    const layout = timelineLayout({ rowHeight: (row) => row.dataset.itemId === "1.0" ? 1000 : 300 });
    const work = [
      makeItem({ item_id: "1.0", kind: "agent_chat", payload: "Reply" }),
      makeItem({ item_id: "2.0", kind: "agent_reasoning", payload: "thinking" }),
      makeItem({ item_id: "2.1", kind: "agent_code", payload: "code" }),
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
      makeItem({ item_id: "0.0", kind: "agent_chat", payload: "Earlier reply" }),
      makeItem({ item_id: "1.0", kind: "agent_reasoning", payload: "thinking" }),
      makeItem({ item_id: "1.1", kind: "agent_code", payload: "code" }),
      makeItem({ item_id: "1.2", kind: "code_output", payload: "output" }),
      makeItem({ item_id: "2.0", kind: "agent_chat", payload: "Later reply" }),
      makeItem({ item_id: "3.0", kind: "agent_chat", payload: "Latest reply" }),
    ]} />);
    layout.resize();
    const toggle = screen.getByTestId("turn-toggle");
    fireEvent.click(toggle);
    layout.scrollTo(750);
    // meiva:note
    // The layout model has no sticky positioning, so the stuck header's box is given directly.
    expect(layout.rowTop("1.0")).toBeLessThan(0);
    const header = toggle.closest<HTMLElement>("[data-turn-header]")!;
    const stuck = vi.spyOn(header, "getBoundingClientRect").mockReturnValue(DOMRect.fromRect({ y: BAR_HEIGHT_PX + BAR_STICKY_TOP_GAP_PX, height: 40 }));
    fireEvent.click(toggle);
    stuck.mockRestore();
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
    makeItem({ item_id: "1.0", kind: "inbound_chat", source: "user", payload: "Human message" }),
    makeItem({ item_id: "2.0", kind: "agent_reasoning", payload: "Thinking body" }),
    makeItem({ item_id: "2.1", kind: "agent_code", payload: "print('result')" }),
    makeItem({ item_id: "2.2", kind: "code_output", payload: "result" }),
    makeItem({ item_id: "3.0", kind: "agent_chat", payload: "Agent reply" }),
  ];
  it("keeps primary messages headerless and only expanded work headers sticky", () => {
    const { container } = render(<TimelineView items={items} />);
    revealCollapsedCards();
    const titles = [...screen.getAllByTestId("card-toggle"), ...screen.getAllByTestId("turn-toggle")];
    expect(titles).toHaveLength(4);
    for (const id of ["1.0", "3.0"]) {
      const row = container.querySelector<HTMLElement>(`.timeline-item[data-item-id="${id}"]`)!;
      expect(row.querySelector('[data-testid="card-toggle"]')).toBeNull();
    }
    for (const title of titles) {
      expect(title.classList.contains("sticky")).toBe(false);
      if (title.dataset.testid === "turn-toggle") {
        const header = title.closest<HTMLElement>("[data-turn-header]")!;
        expect(header.classList.contains("sticky")).toBe(title.getAttribute("aria-expanded") === "true");
      }
      expect(container.contains(title)).toBe(true);
    }
    const viewport = screen.getByTestId("scroll-viewport");
    act(() => { viewport.scrollTop = 450; fireEvent.scroll(viewport); });
    for (const title of titles) expect(container.contains(title)).toBe(true);
  });
  it("opens a quote source below the 100px sticky header measured on a 390px timeline", () => {
    let headerHeight = 100;
    const layout = timelineLayout({
      rowHeight: 100,
      height: (node) => node.hasAttribute("data-turn-header") ? headerHeight : undefined,
    });
    const work = Array.from({ length: 15 }, (_, index) => ({
      ...makeItem({ item_id: `2.${index}`, kind: "agent_reasoning", payload: `Step ${index}` }),
      source_message_id: `work-${index}`, source_block_idx: 0,
    }));
    const { container } = render(<div style={{ width: 390 }}><TimelineView threadKey="42" items={[
      ...work,
      makeItem({ item_id: "3.0", kind: "agent_chat", payload: "Ready" }),
      { ...makeItem({ item_id: "4.0", kind: "inbound_chat", source: "user", payload: "Question" }), quote: {
        source_agent_id: 42, source_item_id: "2.4", source_message_id: "work-4", author: "Agent", created_at: "", text: "Step 4", source_block_idx: 0,
      } },
    ]} /></div>);
    fireEvent.click(container.querySelector('[data-quote-exclude] button')!);
    expect(screen.getByTestId("turn-toggle").getAttribute("aria-expanded")).toBe("true");
    expect(layout.rowTop("2.4")).toBe(164);
    headerHeight = 76;
    layout.resize();
    expect(layout.rowTop("2.4")).toBe(140);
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

it("renders zero-step Host prompts as a human bubble followed by Working", () => {
  const prompt = {
    ...makeItem({ kind: "inbound_chat", source: "user", item_id: "h10.0", payload: "hello" }),
    hostWorkTurn: { id: "host-1", active: true, startedAt: null, endedAt: null },
  };
  render(<TimelineView items={[prompt]} turnActive />);
  const bubble = screen.getByTestId("user-message-bubble");
  const header = screen.getByTestId("pending-live-activity-window");
  expect(bubble.textContent).toBe("hello");
  expect(header.textContent).toBe("Working");
  expect(bubble.compareDocumentPosition(header) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
});

it("keeps the running Agent card in the merged work block and settles the complete span", () => {
  const now = Date.now();
  const prior = {
    ...makeItem({ kind: "inbound_chat", source: "schedule", item_id: "h10.0", payload: "Schedule" }),
    hostWorkTurn: { id: "host-1", active: false, startedAt: new Date(now - 180_000).toISOString(), endedAt: new Date(now - 120_000).toISOString() },
  };
  const sender = "agent:01a27447-9673-7cd2-8e83-bc8b399fd9f1";
  const running = {
    ...makeItem({ kind: "inbound_chat", source: agentSource(sender, "Gateway Sessions", "9934"), item_id: "h11.0", payload: "Message" }),
    hostWorkTurn: { id: "host-2", active: true, startedAt: new Date(now - 60_000).toISOString(), endedAt: null },
  };
  const queued = {
    ...makeItem({ kind: "inbound_chat", source: sender, item_id: "h12.0", payload: "Queued" }),
    hostWorkTurn: { id: "host-3", active: false, startedAt: null, endedAt: null },
  };
  const { rerender } = render(<TimelineView items={[prior, running, queued]} turnActive />);
  expect(screen.getAllByTestId("turn-toggle")).toHaveLength(1);
  expect(screen.getByTestId("turn-toggle").textContent).toContain("Working for 3m");
  revealCollapsedCards();
  const card = screen.getByText("Message from Gateway Sessions (#9934)");
  expect(card.closest("[data-virtual-group]")).toBe(screen.getByTestId("turn-toggle").closest("[data-virtual-group]"));
  const settled = { ...running, hostWorkTurn: { ...running.hostWorkTurn, active: false, endedAt: new Date(now).toISOString() } };
  rerender(<TimelineView items={[prior, settled, queued]} />);
  expect(screen.getAllByTestId("turn-toggle")).toHaveLength(1);
  expect(screen.getByTestId("turn-toggle").textContent).toContain("Worked for 3m");
});

describe("steered hostWorkTurn split TurnBlocks", () => {
  const hostWorkTurn = {
    id: "host-live:agent:0:56",
    active: true,
    startedAt: "2026-12-15T16:00:00.000Z",
    endedAt: null,
  };
  const heights: Record<string, number> = {
    "0.0": 36,
    "2.0": 2336,
    "4.0": 2236,
    "6.0": 1000,
  };
  const baseItems = [
    makeItem({ item_id: "0.0", kind: "inbound_chat", source: "user", payload: "initial prompt" }),
    { ...makeItem({ item_id: "1.0", kind: "agent_reasoning", payload: "work run 1" }), hostWorkTurn },
    makeItem({ item_id: "2.0", kind: "agent_chat", payload: "public reply 1" }),
    { ...makeItem({ item_id: "3.0", kind: "agent_reasoning", payload: "work run 2" }), hostWorkTurn },
    makeItem({ item_id: "4.0", kind: "agent_chat", payload: "public reply 2" }),
    { ...makeItem({ item_id: "5.0", kind: "agent_reasoning", payload: "work run 3" }), hostWorkTurn },
    makeItem({ item_id: "6.0", kind: "agent_chat", payload: "public reply 3" }),
  ];

  it("assigns distinct data-turn-id and data-item-id from each TurnBlock's first member", () => {
    const { container } = render(<TimelineView items={baseItems} turnActive />);
    const turns = Array.from(container.querySelectorAll<HTMLElement>("[data-turn-id]"));
    expect(turns).toHaveLength(3);
    expect(turns.map((el) => el.getAttribute("data-turn-id"))).toEqual(["1.0", "3.0", "5.0"]);
    expect(turns.map((el) => el.getAttribute("data-item-id"))).toEqual(["1.0", "3.0", "5.0"]);
  });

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
      makeItem({ item_id: "6.1", kind: "agent_chat", payload: "streaming follow-up", partial: true }),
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
