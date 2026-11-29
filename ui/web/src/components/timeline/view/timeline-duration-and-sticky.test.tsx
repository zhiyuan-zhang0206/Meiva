import { act, fireEvent, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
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
    const sentAt = Date.now() - 2_500;
    const outbound = {
      ...makeItem({ kind: "inbound_chat", source: "user", item_id: "_local.chat", payload: "hello" }),
      browser_send_id: "web-send:chat", startsLocalWork: true, localSend: { state: "sending" as const },
    };
    const accepted = { ...outbound, item_id: "1.0", localSend: undefined };
    const reply = (payload: string) => ({ ...makeItem({ kind: "agent_chat", item_id: "2.0", payload }), partial: true });
    const { rerender, unmount } = render(
      <TimelineView items={[outbound]} turnActive workingStartedAt={sentAt} />,
    );
    expect(screen.getByTestId("user-message-bubble").textContent).toBe("hello");
    const header = screen.getByTestId("pending-live-activity-window");
    const slot = header.closest("[data-virtual-group]");
    expect(header.textContent).toContain("Working for 2s");
    expect(screen.queryByTestId("turn-toggle")).toBeNull();

    for (const pending of ["", "  \n", "**", "```", "```py\n", "![alt](https://exa"]) {
      rerender(<TimelineView items={[accepted, reply(pending)]} turnActive workingStartedAt={sentAt} />);
      expect(screen.getByTestId("pending-live-activity-window").closest("[data-virtual-group]")).toBe(slot);
      expect(document.querySelector('[data-item-id="2.0"]')).toBeNull();
    }

    rerender(<TimelineView items={[accepted, reply("**an")]} turnActive workingStartedAt={sentAt} />);
    expect(screen.queryByTestId("pending-live-activity-window")).toBeNull();
    expect(document.querySelector('[data-item-id="2.0"]')?.closest("[data-virtual-group]")).toBe(slot);
    expect(screen.getByText(/an/)).toBeTruthy();

    const settled = [{ ...accepted, startsLocalWork: false }, { ...reply("**answer**"), partial: undefined, model_call_ms: 4_100 }];
    rerender(<TimelineView items={settled} />);
    expect(document.querySelector('[data-item-id="2.0"]')?.closest("[data-virtual-group]")).toBe(slot);
    expect(screen.queryByTestId("worked-activity-window")).toBeNull();
    expect(screen.queryByTestId("turn-toggle")).toBeNull();
    unmount();
    render(<TimelineView items={settled} />);
    expect(screen.queryByTestId("worked-activity-window")).toBeNull();
    expect(screen.queryByTestId("pending-live-activity-window")).toBeNull();

    render(<TimelineView items={[accepted, makeItem({ kind: "agent_chat", item_id: "3.0", payload: "---" })]} />);
    expect(document.querySelector('[data-item-id="3.0"]')).not.toBeNull();
  });

  it("hands an external harness's live reply to its transcript row inside the same slot", () => {
    const sentAt = Date.now() - 2_000;
    const prompt = {
      ...makeItem({ kind: "inbound_chat", source: "user", item_id: "h10.0", payload: "hi" }),
      browser_send_id: "web-send:ext", startsLocalWork: true,
    };
    const live = { ...makeItem({ kind: "agent_chat", item_id: "live.turn-1.n0", payload: "Hel" }), partial: true };
    const { rerender } = render(<TimelineView items={[prompt]} turnActive workingStartedAt={sentAt} />);
    const slot = screen.getByTestId("pending-live-activity-window").closest("[data-virtual-group]");
    rerender(<TimelineView items={[prompt, { ...live, payload: " " }]} turnActive workingStartedAt={sentAt} />);
    expect(screen.getByTestId("pending-live-activity-window").closest("[data-virtual-group]")).toBe(slot);

    rerender(<TimelineView items={[prompt, live]} turnActive workingStartedAt={sentAt} />);
    expect(screen.queryByTestId("pending-live-activity-window")).toBeNull();
    expect(document.querySelector('[data-item-id="live.turn-1.n0"]')?.closest("[data-virtual-group]")).toBe(slot);

    const committed = makeItem({ kind: "agent_chat", item_id: "h11.0", payload: "Hello there" });
    rerender(<TimelineView items={[{ ...prompt, startsLocalWork: false }, committed]} />);
    expect(document.querySelectorAll('[data-item-id^="live."]')).toHaveLength(0);
    expect(document.querySelector('[data-item-id="h11.0"]')?.closest("[data-virtual-group]")).toBe(slot);
    expect(screen.queryByTestId("worked-activity-window")).toBeNull();
    expect(screen.queryByTestId("turn-toggle")).toBeNull();
  });

  it("keeps the empty work slot after the latest human row of a busy stretch", () => {
    const sentAt = Date.now() - 2_000;
    const first = {
      ...makeItem({ kind: "inbound_chat", source: "user", item_id: "1.0", payload: "first" }),
      browser_send_id: "web-send:first", startsLocalWork: true,
    };
    const busyLocal = {
      ...makeItem({ kind: "inbound_chat", source: "user", item_id: "_local.second", payload: "second" }),
      browser_send_id: "web-send:second", localSend: { state: "sending" as const },
    };
    const busyCanonical = { ...busyLocal, item_id: "2.0", localSend: undefined };
    const order = () => [...document.querySelectorAll("[data-virtual-group]")].map((group) =>
      group.querySelector('[data-testid="pending-live-activity-window"]')
        ? "working" : group.querySelector('[data-testid="user-message-bubble"]')?.textContent);
    const { rerender } = render(<TimelineView items={[first]} turnActive workingStartedAt={sentAt} />);
    const slot = screen.getByTestId("pending-live-activity-window").closest("[data-virtual-group]");
    rerender(<TimelineView items={[first, busyLocal]} turnActive workingStartedAt={sentAt} />);
    expect(order()).toEqual(["first", "second", "working"]);
    rerender(<TimelineView items={[first, busyCanonical]} turnActive workingStartedAt={sentAt} />);
    expect(order()).toEqual(["first", "second", "working"]);
    expect(screen.getByTestId("pending-live-activity-window").closest("[data-virtual-group]")).toBe(slot);
    rerender(<TimelineView items={[first, busyCanonical, makeItem({ kind: "agent_chat", item_id: "3.0", payload: "both" })]} turnActive workingStartedAt={sentAt} />);
    expect(document.querySelector('[data-item-id="3.0"]')?.closest("[data-virtual-group]")).toBe(slot);
  });

  it("keeps Working continuous under a busy second turn after reply 1 settles until reply 2 swaps into the same slot", () => {
    const sentAt1 = Date.now() - 4_000;
    const sentAt2 = Date.now() - 2_000;
    const first = {
      ...makeItem({ kind: "inbound_chat", source: "user", item_id: "63.0", payload: "first", created_at: new Date(sentAt1).toISOString() }),
      browser_send_id: "web-send:first", startsLocalWork: true,
    };
    const reply1 = makeItem({ kind: "agent_chat", item_id: "64.1", payload: "Reply 1" });
    const secondLocal = {
      ...makeItem({ kind: "inbound_chat", source: "user", item_id: "_local.second", payload: "second", created_at: new Date(sentAt2).toISOString() }),
      browser_send_id: "web-send:second", localSend: { state: "accepted" as const },
    };
    const secondCanonical = { ...secondLocal, item_id: "65.0", localSend: undefined };
    const keepalive = { ...makeItem({ kind: "agent_reasoning", item_id: "66.0", payload: "" }), llmWaiting: true, partial: true };
    const reply2 = makeItem({ kind: "agent_chat", item_id: "66.1", payload: "Reply 2" });

    const { rerender } = render(<TimelineView items={[first, reply1, secondLocal]} turnActive workingStartedAt={sentAt1} />);
    const slot2 = screen.getByTestId("pending-live-activity-window").closest("[data-virtual-group]");
    expect(screen.getByTestId("pending-live-activity-window").textContent).toContain("Working for 2s");

    rerender(<TimelineView items={[first, reply1, secondCanonical]} turnActive workingStartedAt={sentAt1} />);
    expect(screen.getByTestId("pending-live-activity-window").closest("[data-virtual-group]")).toBe(slot2);

    rerender(<TimelineView items={[first, reply1, secondCanonical, keepalive]} turnActive workingStartedAt={sentAt1} />);
    expect(screen.getByTestId("pending-live-activity-window").closest("[data-virtual-group]")).toBe(slot2);

    rerender(<TimelineView items={[first, reply1, secondCanonical, reply2]} turnActive workingStartedAt={sentAt1} />);
    expect(screen.queryByTestId("pending-live-activity-window")).toBeNull();
    expect(document.querySelector('[data-item-id="66.1"]')?.closest("[data-virtual-group]")).toBe(slot2);

    const failedSecond = { ...secondLocal, localSend: { state: "failed" as const } };
    rerender(<TimelineView items={[first, reply1, failedSecond]} turnActive workingStartedAt={sentAt1} />);
    expect(screen.queryByTestId("pending-live-activity-window")).toBeNull();
  });

  it("does not prematurely settle Turn 1 or flash Context when a busy local send arrives during llmWaiting or reasoning", () => {
    const sentAt = Date.now() - 3_000;
    const first = {
      ...makeItem({ kind: "inbound_chat", source: "user", item_id: "10.0", payload: "first", created_at: new Date(sentAt).toISOString() }),
      browser_send_id: "web-send:t1", startsLocalWork: true,
    };
    const waiting = { ...makeItem({ kind: "agent_reasoning", item_id: "11.0", payload: "" }), llmWaiting: true, partial: true };
    const busyLocal = {
      ...makeItem({ kind: "inbound_chat", source: "user", item_id: "_local.t2", payload: "second", created_at: new Date(sentAt + 500).toISOString() }),
      browser_send_id: "web-send:t2", localSend: { state: "accepted" as const },
    };

    const { rerender } = render(<TimelineView items={[first, waiting, busyLocal]} turnActive workingStartedAt={sentAt} />);
    expect(screen.getAllByTestId("pending-live-activity-window")).toHaveLength(1);
    expect(screen.getByTestId("pending-live-activity-window").textContent).toContain("Working for 3s");
    expect(screen.queryByText("Context")).toBeNull();

    const reasoning = makeItem({ kind: "agent_reasoning", item_id: "11.0", payload: "thinking deeply", reasoningStartedAt: sentAt + 1_000 });
    rerender(<TimelineView items={[first, reasoning, busyLocal]} turnActive workingStartedAt={sentAt} />);
    const toggle = screen.getByTestId("turn-toggle");
    expect(toggle.textContent).toContain("Working for 3s");
    expect(screen.queryByTestId("pending-live-activity-window")).toBeNull();

    const remotePrompt = makeItem({ kind: "inbound_chat", source: "user", item_id: "20.0", payload: "from other tab" });
    const remoteReasoning = makeItem({ kind: "agent_reasoning", item_id: "21.0", payload: "working on remote", reasoningStartedAt: sentAt + 1_000 });
    rerender(<TimelineView items={[remotePrompt, remoteReasoning, busyLocal]} turnActive />);
    const groups = [...document.querySelectorAll("[data-virtual-group]")];
    const turnIdx = groups.findIndex((g) => g.querySelector('[data-testid="turn-toggle"]'));
    const busyIdx = groups.findIndex((g) => g.querySelector('[data-item-id="_local.t2"]'));
    expect(turnIdx).toBeGreaterThan(-1);
    expect(busyIdx).toBeGreaterThan(turnIdx);

    const directReply = makeItem({ kind: "agent_chat", item_id: "11.1", payload: "Direct!" });
    rerender(<TimelineView items={[first, waiting, directReply]} turnActive workingStartedAt={sentAt} />);
    expect(screen.queryByTestId("pending-live-activity-window")).toBeNull();
    expect(screen.queryByTestId("turn-toggle")).toBeNull();
    expect(screen.getByText("Direct!")).toBeTruthy();
  });

  it("does not let a historical unanswered browser send hijack a new send or heartbeat Working clock", () => {
    const oldAt = Date.now() - 600_000;
    const newAt = Date.now() - 2_000;
    const historical = {
      ...makeItem({ kind: "inbound_chat", source: "user", item_id: "5.0", payload: "cancelled earlier", created_at: new Date(oldAt).toISOString() }),
      browser_send_id: "web-send:old",
    };
    const fresh = {
      ...makeItem({ kind: "inbound_chat", source: "user", item_id: "6.0", payload: "new prompt", created_at: new Date(newAt).toISOString() }),
      browser_send_id: "web-send:new", startsLocalWork: true,
    };

    const { rerender } = render(<TimelineView items={[historical, fresh]} turnActive workingStartedAt={newAt} />);
    expect(screen.getByTestId("pending-live-activity-window").textContent).toContain("Working for 2s");

    const hb = makeItem({ kind: "agent_reasoning", item_id: "7.0", payload: "heartbeat step", reasoningStartedAt: newAt });
    rerender(<TimelineView items={[historical, hb]} turnActive lastEventAt={newAt} />);
    expect(screen.getByTestId("turn-toggle").textContent).toContain("Working for 2s");
  });

  it("keeps an expandable Worked row when observable detail precedes the reply, live or committed together", () => {
    const sentAt = Date.now() - 2_000;
    const prompt = {
      ...makeItem({ kind: "inbound_chat", source: "user", item_id: "h1.0", payload: "hi" }),
      browser_send_id: "web-send:detail", startsLocalWork: true,
    };
    const thought = makeItem({ kind: "agent_reasoning", item_id: "h2.0", payload: "public thought", reasoning_ms: 900 });
    const answer = makeItem({ kind: "agent_chat", item_id: "h3.0", payload: "Answer" });
    const { rerender } = render(<TimelineView items={[prompt]} turnActive workingStartedAt={sentAt} />);
    const slot = screen.getByTestId("pending-live-activity-window").closest("[data-virtual-group]");
    rerender(<TimelineView items={[{ ...prompt, startsLocalWork: false }, thought, answer]} />);
    const toggle = screen.getByTestId("turn-toggle");
    expect(toggle.closest("[data-virtual-group]")).toBe(slot);
    expect(toggle.textContent).toContain("Worked");
    expect(document.querySelector('[data-item-id="h3.0"]')?.closest("[data-virtual-group]")).not.toBe(slot);
    fireEvent.click(toggle);
    expect(screen.getByTestId("card-toggle")).toBeTruthy();
  });

  it("settles a system-note work block to Context in the same commit as the first drawable reply and never flashes Context when empty", () => {
    const sentAt = Date.now() - 2_000;
    const prompt = {
      ...makeItem({ kind: "inbound_chat", source: "user", item_id: "42.0", payload: "hi" }),
      browser_send_id: "web-send:sysnote", startsLocalWork: true,
    };
    const note = makeItem({ kind: "system_marker", source: "skill_recall", item_id: "43.0", payload: "Loaded skill" });
    const partialReply = { ...makeItem({ kind: "agent_chat", item_id: "44.1", payload: "READY" }), partial: true };
    const { rerender } = render(<TimelineView items={[prompt]} turnActive workingStartedAt={sentAt} />);
    const slot = screen.getByTestId("pending-live-activity-window").closest("[data-virtual-group]");

    rerender(<TimelineView items={[prompt, note]} turnActive workingStartedAt={sentAt} />);
    expect(screen.getByTestId("turn-toggle").closest("[data-virtual-group]")).toBe(slot);
    expect(screen.getByTestId("turn-toggle").textContent).toContain("Working for 2s");

    rerender(<TimelineView items={[prompt, note, partialReply]} turnActive workingStartedAt={sentAt} />);
    expect(screen.getByTestId("turn-toggle").closest("[data-virtual-group]")).toBe(slot);
    expect(screen.getByTestId("turn-toggle").textContent).toBe("Context");
    expect(screen.queryByText(/Working for/)).toBeNull();
    expect(screen.getByText("READY")).toBeTruthy();

    rerender(<TimelineView items={[prompt]} turnActive={false} />);
    expect(screen.queryByTestId("pending-live-activity-window")).toBeNull();
    expect(screen.queryByTestId("worked-activity-window")).toBeNull();
    expect(screen.queryByTestId("turn-toggle")).toBeNull();
  });

  it("keeps the same Work group when public reasoning replaces the wait, then counts actual work once", () => {
    const sentAt = Date.now() - 3_000;
    const outbound = {
      ...makeItem({ kind: "inbound_chat", source: "user", item_id: "1.0", payload: "hello" }),
      browser_send_id: "web-send:chat", startsLocalWork: true,
    };
    const { rerender } = render(<TimelineView items={[outbound]} turnActive workingStartedAt={sentAt} />);
    const work = screen.getByTestId("pending-live-activity-window").closest("[data-turn-id]");
    const reasoning = makeItem({ kind: "agent_reasoning", item_id: "2.0", payload: "public reasoning", reasoningStartedAt: sentAt + 2_000 });
    rerender(<TimelineView items={[outbound, reasoning]} turnActive workingStartedAt={sentAt} />);
    expect(screen.getByTestId("turn-toggle").closest("[data-turn-id]")).toBe(work);
    expect(screen.getByTestId("turn-toggle").textContent).toContain("Working for 3s");
    expect(screen.queryByTestId("pending-live-activity-window")).toBeNull();
    fireEvent.click(screen.getByTestId("turn-toggle"));
    expect(screen.getByTestId("card-toggle")).toBeTruthy();

    const measured = { ...reasoning, created_at: new Date(sentAt + 6_000).toISOString(), model_call_ms: 4_000 };
    const code = { ...measured, item_id: "2.1", kind: "agent_code" as const, payload: "tool code" };
    const result = makeItem({ kind: "code_output", item_id: "3.0", payload: "done", exec_ms: 3_000, created_at: new Date(sentAt + 8_000).toISOString() });
    const answer = { ...makeItem({ kind: "agent_chat", item_id: "4.0", payload: "answer" }), created_at: new Date(sentAt + 16_000).toISOString(), model_call_ms: 4_000 };
    rerender(<TimelineView items={[{ ...outbound, startsLocalWork: false }, measured, code, result, answer]} />);
    const settled = screen.getByTestId("turn-toggle");
    expect(settled.closest("[data-turn-id]")).toBe(work);
    expect(settled.textContent).toContain("Worked for 10s");
    expect(settled.getAttribute("aria-expanded")).toBe("true");
  });

  const runToggle = () => screen.getByTestId("turn-toggle");
  it("streaming code block inside the active last turn shows a live 'Writing code for'", () => {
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
            codeStartedAt: Date.now() - 3_000,
          }),
        ]}
      />,
    );
    expect(runToggle().getAttribute("aria-expanded")).toBe("true");
    expect(screen.getByText(/Writing code for/)).toBeTruthy();
  });
  it("active last turn header shows the unified 'Working for' header and no inner scrollport", () => {
    setUserSettings({ "display.expand_working_block": true });
    const { container } = render(
      <TimelineView
        turnActive
        items={[
          makeItem({ item_id: "1.0", kind: "agent_reasoning", payload: "hmm" }),
        ]}
      />,
    );
    expect(container.querySelector('[data-live-activity-window="true"]')).not.toBeNull();
    expect(screen.queryByTestId("activity-scroll-viewport")).toBeNull();
    expect(runToggle().textContent).toContain("Working");
    expect(runToggle().closest("[data-turn-header]")?.textContent).toContain("1 turn");
  });
  it("folds llmWaiting keepalive into the active turn as Thinking without spawning an extra block", () => {
    setUserSettings({ "display.expand_working_block": true });
    const now = Date.now();
    const { container } = render(
      <TimelineView
        turnActive
        items={[
          makeItem({ item_id: "1.0", kind: "inbound_chat", source: "user", payload: "hello" }),
          makeItem({
            item_id: "2.0",
            kind: "agent_reasoning",
            payload: "",
            llmWaiting: true,
            partial: true,
            reasoningStartedAt: now - 2_000,
          }),
        ]}
      />,
    );
    expect(screen.queryByTestId("pending-live-activity-window")).toBeNull();
    expect(container.querySelectorAll("[data-turn-id]")).toHaveLength(1);
    expect(runToggle().textContent).toContain("Working for");
    expect(screen.getByTestId("card-toggle").textContent).toContain("Thinking for");
    expect(container.textContent).not.toContain("Waiting for model");
  });
  it("a system-only active turn below 1s renders 'Working for 1s'", () => {
    render(
      <TimelineView
        turnActive
        items={[
          makeItem({
            item_id: "1.0",
            kind: "inbound_chat",
            source: "schedule:1",
            payload: "wake",
            created_at: new Date().toISOString(),
          }),
        ]}
      />,
    );
    expect(runToggle().textContent).toContain("Working for 1s");
  });
  it("completed single-code-block turn shows 'Worked for' and the rounds count", () => {
    render(
      <TimelineView
        items={[
          makeItem({ item_id: "1.0", kind: "agent_chat", payload: "hi" }),
          makeItem({
            item_id: "2.0",
            kind: "agent_code",
            payload: "x = 1",
            code_elapsed_ms: 5_000,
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
  it("completed work turn with unmeasured 0ms single-point timestamp shows plain Worked while detail chip keeps plain Thinking", () => {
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
  it("shows plain Worked for same-second unmeasured agent_reasoning + hidden agent_chat (#8097) and Worked for 1s when reasoning_ms is measured", () => {
    const ts = "2026-11-22T04:08:02.000Z";
    const { rerender } = render(
      <TimelineView
        items={[
          makeItem({ item_id: "1.0", kind: "agent_chat", payload: "hi" }),
          makeItem({ item_id: "2.0", kind: "agent_reasoning", payload: "thought", created_at: ts }),
          makeItem({ item_id: "2.1", kind: "agent_chat", user_facing: false, payload: "internal", created_at: ts }),
          makeItem({ item_id: "3.0", kind: "agent_chat", payload: "done" }),
        ]}
      />,
    );
    expect(runToggle().textContent).toBe("Worked");
    expect(screen.queryByRole("img")).toBeNull();

    rerender(
      <TimelineView
        items={[
          makeItem({ item_id: "1.0", kind: "agent_chat", payload: "hi" }),
          makeItem({ item_id: "2.0", kind: "agent_reasoning", payload: "thought", created_at: ts, reasoning_ms: 400 }),
          makeItem({ item_id: "2.1", kind: "agent_chat", user_facing: false, payload: "internal", created_at: ts }),
          makeItem({ item_id: "3.0", kind: "agent_chat", payload: "done" }),
        ]}
      />,
    );
    expect(runToggle().textContent).toBe("Worked for 1s");
  });
  it("live and settled headers share the work block's wall-clock span from its first item", () => {
    const now = Date.now();
    const items = [
      makeItem({ item_id: "1.0", kind: "agent_chat", payload: "hi" }),
      makeItem({
        item_id: "2.0",
        kind: "inbound_chat",
        source: "schedule:1",
        payload: "wake",
        created_at: new Date(now - 6 * 60_000).toISOString(),
      }),
      makeItem({
        item_id: "3.0",
        kind: "agent_code",
        payload: "x = 1",
        code_elapsed_ms: 17_000,
        created_at: new Date(now).toISOString(),
      }),
    ];
    const { container, rerender } = render(<TimelineView turnActive items={items} />);
    expect(runToggle().textContent).toContain("Working for 6m");
    rerender(<TimelineView items={items} />);
    expect(container.querySelector('[data-live-activity-window="true"]')).toBeNull();
    expect(runToggle().textContent).toContain("Worked for 6m");
  });
  it("sums active work segments across inter-turn idle gaps in both Working and Worked headers", () => {
    const MIN = 60_000;
    const now = Date.now();
    const base = now - 73 * MIN;
    const liveItems = [
      makeItem({ item_id: "1.0", kind: "agent_chat", payload: "hi" }),
      makeItem({
        item_id: "2.0",
        kind: "agent_code",
        payload: "x = 1",
        created_at: new Date(base).toISOString(),
      }),
      makeItem({
        item_id: "3.0",
        kind: "code_output",
        payload: "ok",
        exec_ms: 10 * MIN,
        created_at: new Date(base + 10 * MIN).toISOString(),
      }),
      makeItem({
        item_id: "4.0",
        kind: "inbound_chat",
        source: "agent:228",
        payload: "next",
        created_at: new Date(base + 70 * MIN).toISOString(),
      }),
      makeItem({
        item_id: "5.0",
        kind: "agent_code",
        payload: "y = 2",
        created_at: new Date(base + 71 * MIN).toISOString(),
      }),
    ];
    const { rerender } = render(<TimelineView turnActive items={liveItems} />);
    expect(runToggle().textContent).toContain("Working for 13m");

    const settledItems = [
      ...liveItems,
      makeItem({
        item_id: "6.0",
        kind: "code_output",
        payload: "done",
        exec_ms: 9 * MIN,
        created_at: new Date(base + 80 * MIN).toISOString(),
      }),
    ];
    rerender(<TimelineView items={settledItems} />);
    expect(runToggle().textContent).toContain("Worked for 20m");
  });
  it("live timer adds the streaming block's elapsed to the committed total", () => {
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
            reasoning_ms: 10_000,
            created_at: new Date(now - 3_500).toISOString(),
          }),
          makeItem({
            item_id: "3.0",
            kind: "agent_code",
            payload: "x = 1",
            codeStartedAt: now - 3_000,
            created_at: new Date(now - 3_000).toISOString(),
          }),
        ]}
      />,
    );
    const toggle = runToggle();
    expect(toggle.textContent).toContain("Working for 13s");
    expect(toggle.closest("[data-turn-header]")?.textContent).toContain("1 turn");
  });
  it("counts from the first render on an unstamped live block without lastEventAt", () => {
    render(
      <TimelineView
        turnActive
        items={[
          makeItem({ item_id: "1.0", kind: "agent_chat", payload: "hi" }),
          makeItem({
            item_id: "2.0",
            kind: "agent_reasoning",
            payload: "hmm",
            reasoning_ms: 4_000,
            created_at: null,
          }),
        ]}
      />,
    );
    expect(runToggle().textContent).toContain("Working for 1s");
  });
  it("renders PendingLiveActivityWindow when turnActive is true right after a human message", () => {
    render(
      <TimelineView
        turnActive
        items={[
          makeItem({
            item_id: "1.0",
            kind: "inbound_chat",
            source: "user",
            payload: "do it",
            created_at: new Date().toISOString(),
          }),
        ]}
      />,
    );
    const pending = screen.getByTestId("pending-live-activity-window");
    expect(pending.textContent).toBe("Working for 1s");
    expect(pending.querySelector("svg")).toBeTruthy();
    expect(pending.querySelector(".animate-spin")).toBeNull();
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
