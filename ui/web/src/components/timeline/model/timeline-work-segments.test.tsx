import { screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { RuntimeTimelinePage } from "@/lib/contracts/types";
import { RuntimeTimelinePool } from "@/lib/timeline/runtime-timeline-pool";

import { ChatMarkdownMock, ScrollAreaMock, cleanupTimelineTest, makeItem, render } from "../view/timeline-test-mock";
import { TimelineView } from "..";

type TimelineStore = NonNullable<ReturnType<RuntimeTimelinePool["peekStore"]>>;

function makeTimelineStore(): TimelineStore {
  const pool = new RuntimeTimelinePool(
    { getRuntimeTimeline: () => Promise.reject(new Error("page supplied by test")) },
    Date.now,
  );
  pool.select(42);
  const store = pool.peekStore(42);
  pool.dispose();
  if (store === null) throw new Error("timeline store unavailable");
  return store;
}

vi.mock("@/components/content/markdown", () => ({ ChatMarkdown: ChatMarkdownMock }));
vi.mock("@/components/ui/scroll-area", () => ({ ScrollArea: ScrollAreaMock }));
afterEach(() => {
  vi.restoreAllMocks();
  cleanupTimelineTest();
});

describe("steering during an open runtime turn", () => {
  const now = Date.parse("2026-12-05T12:22:00.000Z");
  const at = (seconds: number) => new Date(now + seconds * 1000).toISOString();
  type Event = RuntimeTimelinePage["items"][number];
  const event = (
    seq: string, kind: Event["kind"], start: number, end: number, body: Event["body"],
    turnId: string | null = "provider-turn",
  ): Event => ({
    schema_version: 2, agent_id: 42, seq, epoch: 0, context_id: "context",
    kind, source_key: `row-${seq}`, turn_id: turnId, block_id: `block-${seq}`,
    provenance: kind === "input" ? "inbound" : "provider",
    started_at: at(start), ended_at: at(end), body_state: body ? "available" : "no_body", body,
  });
  const page = (items: Event[], head: string, active = true): RuntimeTimelinePage => ({
    active_epoch: 0, active_context_id: "context", active_turn_id: active ? "provider-turn" : null,
    active_turn_started_at: active ? at(-1200) : null, head_seq: head, retention_floor: "0",
    scanned_through: head, server_now: at(0), older_before_seq: null, reset_window: false,
    quote_eligible: [], fence: [], fence_after_seq: null, delivery_mode: "prefix", items,
  });
  const opener = event("1", "turn_opened", -1200, -1200, null);
  const pickup = event("4", "input", -4, -4, {
    type: "input", text: "steer now", source: "user", inbound_id: 2, browser_send_id: "steer-2",
  }, null);
  function view(store: TimelineStore) {
    const snapshot = store.snapshot();
    return <TimelineView items={snapshot.items}
      turnActive={snapshot.working} activeTurnStartedAt={snapshot.activeTurnStartedAt} />;
  }

  const draft = (block: string, kind: "reasoning" | "tool_call" | "reply", text: string, start: number, done = false) => ({
    role: "timeline_draft" as const, agent_id: 42, epoch: 0, context_id: "context",
    turn_id: "provider-turn", block_id: block, kind, delta_seq: "1", op: "replace" as const,
    text: kind === "reply" ? `MEIVA_DISPLAY_TO_USER\n${text}` : text,
    ...(kind === "tool_call" ? { source: "command" } : {}),
    started_at: at(start), ended_at: done ? at(start + 1) : null, ...(done ? { done: true } : {}),
  });
  const order = (store: TimelineStore) => store.snapshot().items.map((item) => item.payload).filter(Boolean);
  const below = (upper: Element, lower: Element) =>
    Boolean(upper.compareDocumentPosition(lower) & Node.DOCUMENT_POSITION_FOLLOWING);
  const bubble = (text: string) =>
    screen.getAllByTestId("user-message-bubble").find((row) => row.textContent === text) as Element;

  it("settles live work above a fast second message and keeps Working below it", () => {
    vi.spyOn(Date, "now").mockReturnValue(now);
    const store = makeTimelineStore();
    const earlier = event("2", "reasoning", -1200, -9, { type: "reasoning", text: "earlier reasoning" });
    store.acceptPage(page([earlier], "2"), "tail");
    store.draft(draft("block-5", "tool_call", "pre-pickup command", -9));
    const { rerender } = render(view(store));
    expect(screen.getByTestId("turn-toggle").textContent).toMatch(/^Working for/);
    store.acceptPage(page([pickup], "4"), "after");
    rerender(view(store));
    expect(order(store)).toEqual(["earlier reasoning", "pre-pickup command", "steer now"]);
    expect(screen.getAllByTestId("turn-toggle").map((row) => row.textContent)).toEqual(["Worked for 19m 56s"]);
    expect(below(screen.getByTestId("turn-toggle"), bubble("steer now"))).toBe(true);
    expect(below(bubble("steer now"), screen.getByTestId("pending-live-activity-window"))).toBe(true);
    expect(screen.getByTestId("pending-live-activity-window").textContent).toBe("Working for 4s");
    const command = event("5", "tool_call", -9, -2, {
      type: "tool_call", text: "pre-pickup command", source: "command",
    });
    store.acceptPage({ ...page([command], "5"), fence: ["block-5"] }, "after");
    rerender(view(store));
    expect(order(store)).toEqual(["earlier reasoning", "pre-pickup command", "steer now"]);
    expect(screen.getAllByTestId("turn-toggle").map((row) => row.textContent)).toEqual(["Worked for 19m 56s"]);
    expect(screen.getByTestId("pending-live-activity-window").textContent).toBe("Working for 4s");
    store.draft(draft("block-6", "reasoning", "work after steering", -1));
    rerender(view(store));
    expect(order(store)).toEqual(["earlier reasoning", "pre-pickup command", "steer now", "work after steering"]);
    const toggles = screen.getAllByTestId("turn-toggle");
    expect(toggles.map((row) => row.textContent)).toEqual(["Worked for 19m 56s", "Working for 4s"]);
    expect(below(toggles[0], bubble("steer now")) && below(bubble("steer now"), toggles[1])).toBe(true);
  });

  it.each([
    ["with a sequenced opening", true, at(-1200)],
    ["before the opening is known", false, null],
  ] as const)("keeps pre-pickup drafts above the second message and Working below it %s", (_label, sequenced, opened) => {
    vi.spyOn(Date, "now").mockReturnValue(now);
    const store = makeTimelineStore();
    const first = event("2", "input", -30, -30, {
      type: "input", text: "first message", source: "user", inbound_id: 1, browser_send_id: "first-1",
    }, null);
    store.acceptPage({ ...page(sequenced ? [opener, first] : [first], "2"), active_turn_started_at: opened }, "tail");
    store.draft(draft("block-a", "reasoning", "thinking about the first", -28));
    store.draft(draft("block-b", "reply", "streaming answer", -8));
    const { rerender } = render(view(store));
    store.acceptPage({ ...page([pickup], "4"), active_turn_started_at: opened }, "after");
    rerender(view(store));
    expect(order(store)).toEqual(["first message", "thinking about the first", "streaming answer", "steer now"]);
    expect(screen.getByTestId("turn-toggle").textContent).toMatch(/^Worked for/);
    expect(below(screen.getByTestId("agent-message-prose"), bubble("steer now"))).toBe(true);
    const pending = screen.getAllByTestId("pending-live-activity-window");
    expect(pending.map((row) => row.textContent)).toEqual(["Working for 4s"]);
    expect(below(bubble("steer now"), pending[0])).toBe(true);
  });

  it("moves the pending window below a fast double send without restarting its clock", () => {
    const clock = vi.spyOn(Date, "now").mockReturnValue(now);
    const store = makeTimelineStore();
    const first = event("2", "input", -10, -10, {
      type: "input", text: "first message", source: "user", inbound_id: 1, browser_send_id: "first-1",
    }, null);
    const opened = event("3", "turn_opened", -8, -8, null);
    store.acceptPage({ ...page([first, opened], "3"), active_turn_started_at: at(-8) }, "tail");
    const { rerender } = render(view(store));
    expect(screen.getByTestId("pending-live-activity-window").textContent).toBe("Working for 8s");
    store.acceptPage({ ...page([pickup], "4"), active_turn_started_at: at(-8) }, "after");
    rerender(view(store));
    const pending = screen.getAllByTestId("pending-live-activity-window");
    expect(pending.map((row) => row.textContent)).toEqual(["Working for 8s"]);
    expect(below(bubble("steer now"), pending[0])).toBe(true);
    clock.mockReturnValue(now + 1000);
    store.draft(draft("block-6", "reasoning", "work after steering", -1));
    rerender(view(store));
    expect(screen.queryByTestId("pending-live-activity-window")).toBeNull();
    expect(screen.getByTestId("turn-toggle").textContent).toBe("Working for 9s");
    expect(below(bubble("steer now"), screen.getByTestId("turn-toggle"))).toBe(true);
  });

  it("keeps a reply still streaming at pickup above the steer through its seal", () => {
    vi.spyOn(Date, "now").mockReturnValue(now);
    const store = makeTimelineStore();
    const older = event("2", "reasoning", -25, -19, { type: "reasoning", text: "old work" });
    store.acceptPage(page([opener, older], "2"), "tail");
    store.draft(draft("reply-block", "reply", "long answer", -18));
    const { rerender } = render(view(store));
    store.acceptPage(page([pickup], "4"), "after");
    rerender(view(store));
    expect(order(store)).toEqual(["old work", "long answer", "steer now"]);
    expect(screen.getAllByTestId("turn-toggle").map((row) => row.textContent)).toEqual(["Worked for 19m 41s"]);
    expect(below(screen.getByTestId("agent-message-prose"), bubble("steer now"))).toBe(true);
    expect(screen.getByTestId("pending-live-activity-window").textContent).toBe("Working for 4s");
    expect(below(bubble("steer now"), screen.getByTestId("pending-live-activity-window"))).toBe(true);
    const reply = {
      ...event("5", "reply", -18, -2, { type: "reply", text: "long answer, finished", user_facing: true }),
      block_id: "reply-block", before_pickup_id: 2,
    };
    store.acceptPage({ ...page([reply], "5"), fence: ["reply-block"] }, "after");
    rerender(view(store));
    expect(order(store)).toEqual(["old work", "long answer, finished", "steer now"]);
    store.draft(draft("block-6", "reasoning", "work after steering", -1));
    rerender(view(store));
    expect(order(store)).toEqual(["old work", "long answer, finished", "steer now", "work after steering"]);
    expect(below(screen.getByTestId("agent-message-prose"), bubble("steer now"))).toBe(true);
    expect(screen.getAllByTestId("turn-toggle").map((row) => row.textContent)).toEqual(["Worked for 19m 41s", "Working for 4s"]);
    expect(below(bubble("steer now"), screen.getAllByTestId("turn-toggle").at(-1) as Element)).toBe(true);
  });

  it("keeps the pending window below a fast second message before the turn opening is confirmed", () => {
    vi.spyOn(Date, "now").mockReturnValue(now);
    const store = makeTimelineStore();
    const first = event("2", "input", -10, -10, {
      type: "input", text: "first message", source: "user", inbound_id: 1, browser_send_id: "first-1",
    }, null);
    store.acceptPage({ ...page([first], "2"), active_turn_started_at: at(-8) }, "tail");
    const { rerender } = render(view(store));
    expect(screen.getByTestId("pending-live-activity-window").textContent).toBe("Working for 8s");
    store.acceptPage({ ...page([pickup], "4"), active_turn_started_at: at(-8) }, "after");
    rerender(view(store));
    const pending = screen.getAllByTestId("pending-live-activity-window");
    expect(pending.map((row) => row.textContent)).toEqual(["Working for 8s"]);
    expect(below(bubble("steer now"), pending[0])).toBe(true);
  });

  it("places late-sealed work and its reply by their recorded pickup even when they started after it", () => {
    vi.spyOn(Date, "now").mockReturnValue(now);
    const store = makeTimelineStore();
    const older = event("2", "reasoning", -30, -20, { type: "reasoning", text: "old work" });
    const result = { ...event("5", "tool_result", -20, -2, { type: "tool_result", text: "late result" }), before_pickup_id: 2 };
    const thought = { ...event("6", "reasoning", -2, -1.5, { type: "reasoning", text: "late thought" }), before_pickup_id: 2 };
    const answer = {
      ...event("7", "reply", -1.5, -1, { type: "reply", text: "late answer", user_facing: true }),
      before_pickup_id: 2,
    };
    const fresh = event("8", "reasoning", -1, -0.5, { type: "reasoning", text: "work after steering" });
    store.acceptPage(page([opener, older, pickup, result, thought, answer, fresh], "8"), "tail");
    render(view(store));
    expect(order(store)).toEqual([
      "old work", "late result", "late thought", "late answer", "steer now", "work after steering",
    ]);
    expect(below(screen.getByTestId("agent-message-prose"), bubble("steer now"))).toBe(true);
  });

  it("keeps timed work without a recorded pickup in place when it started after the pickup", () => {
    const store = makeTimelineStore();
    const later = event("5", "reasoning", -2, -1, { type: "reasoning", text: "after the pickup" });
    store.acceptPage(page([opener, pickup, later], "5"), "tail");
    expect(order(store)).toEqual(["steer now", "after the pickup"]);
  });

  it("starts a fresh clock after steering even when older work seals after pickup", () => {
    vi.spyOn(Date, "now").mockReturnValue(now);
    const store = makeTimelineStore();
    const earlier = event("5", "reasoning", -1200, -10, { type: "reasoning", text: "old work recovered later" });
    store.acceptPage(page([opener, pickup, earlier], "5"), "tail");
    const { rerender } = render(view(store));
    expect(screen.getAllByTestId("turn-toggle").map((row) => row.textContent)).toEqual(["Worked for 19m 56s"]);
    expect(screen.getByTestId("pending-live-activity-window").textContent).toBe("Working for 4s");
    const following = event("6", "reasoning", -1, -1, { type: "reasoning", text: "work after steering" });
    store.acceptPage(page([following], "6"), "after");
    rerender(view(store));
    expect(screen.getAllByTestId("turn-toggle").map((row) => row.textContent)).toEqual([
      "Worked for 19m 56s", "Working for 4s",
    ]);
    const terminal = event("7", "turn_ended", -1, -1, null);
    store.acceptPage(page([pickup, earlier, following, terminal], "7", false), "tail");
    rerender(view(store));
    expect(screen.getAllByTestId("turn-toggle").map((row) => row.textContent)).toEqual([
      "Worked for 19m 56s", "Worked for 3s",
    ]);
  });

  it("uses an earlier end even when the terminal row is indexed after pickup", () => {
    vi.spyOn(Date, "now").mockReturnValue(now);
    const store = makeTimelineStore();
    const older = event("2", "reasoning", -1200, -10, { type: "reasoning", text: "previous turn" });
    const terminal = event("5", "turn_ended", -8, -8, null);
    const next = event("6", "turn_opened", -2, -2, null, "next-turn");
    const nextWork = event("7", "reasoning", -1, -1, { type: "reasoning", text: "next turn work" }, "next-turn");
    store.acceptPage({
      ...page([opener, older, pickup, terminal, next, nextWork], "7"),
      active_turn_id: "next-turn", active_turn_started_at: at(-2),
    }, "tail");
    render(view(store));
    expect(store.snapshot().items.find((item) => item.payload === "steer now")?.runtimePickup).toBe("pickup");
    expect(screen.getAllByTestId("turn-toggle").map((row) => row.textContent)).toEqual([
      "Worked for 19m 52s", "Working for 2s",
    ]);
  });

  it.each([
    [-10, "Worked for 4s"],
    [-3, "Worked for 3s"],
    [null, "Worked for 1s"],
  ] as const)("uses witnessed opening %s conservatively on a cold tail", (opened, label) => {
    vi.spyOn(Date, "now").mockReturnValue(now);
    const store = makeTimelineStore();
    const fresh = event("5", "reasoning", -1, -1, { type: "reasoning", text: "work after pickup" });
    const ended = event("6", "turn_ended", 0, 0, null);
    store.acceptPage({
      ...page([pickup, fresh, ended], "6", false),
      turn_openings: opened === null ? [] : [{
        epoch: 0, context_id: "context", turn_id: "provider-turn", seq: "1", started_at: at(opened),
      }],
    }, "tail");
    render(view(store));
    expect(screen.getByTestId("turn-toggle").textContent).toBe(label);
  });

  it("keeps the same pickup clock after paging past a nonhuman inbox entry", () => {
    vi.spyOn(Date, "now").mockReturnValue(now);
    const joined = makeTimelineStore();
    const paged = makeTimelineStore();
    const human = { ...pickup, seq: "3", source_key: "row-3", started_at: at(-20), ended_at: at(-20) };
    const nonhuman = event("4", "input", -16, -16, {
      type: "input", text: "inter-agent input", source: "agent:1", inbound_id: 3,
    }, null);
    const work = event("5", "reasoning", -15, -9, { type: "reasoning", text: "work after pickup" });
    const ended = event("6", "turn_ended", 0, 0, null);
    const opening = { epoch: 0, context_id: "context", turn_id: "provider-turn", seq: "1", started_at: at(-40) };
    joined.acceptPage({ ...page([human, nonhuman, work, ended], "6", false), turn_openings: [opening] }, "tail");
    paged.acceptPage({ ...page([work, ended], "6", false), turn_openings: [opening] }, "tail");
    paged.acceptPage(page([human, nonhuman], "6", false), "older");
    const { rerender } = render(view(joined));
    expect(screen.getByTestId("turn-toggle").textContent).toBe("Worked for 20s");
    rerender(view(paged));
    expect(screen.getByTestId("turn-toggle").textContent).toBe("Worked for 20s");
  });

  it("preserves the observed active turn when a later page settles without its opening marker", () => {
    vi.spyOn(Date, "now").mockReturnValue(now);
    const store = makeTimelineStore();
    store.acceptPage(page([pickup], "4"), "tail");
    const { rerender } = render(view(store));
    expect(screen.getByTestId("pending-live-activity-window").textContent).toBe("Working for 4s");
    const fresh = event("5", "reasoning", -1, -1, { type: "reasoning", text: "after pickup" });
    const ended = event("6", "turn_ended", 0, 0, null);
    store.acceptPage(page([fresh, ended], "6", false), "after");
    rerender(view(store));
    expect(screen.getByTestId("turn-toggle").textContent).toBe("Worked for 4s");
  });

  it("replays agent 2697: the answer sealed after the steering pickup settles above it", () => {
    const base = Date.parse("2026-12-08T03:44:40.000Z");
    vi.spyOn(Date, "now").mockReturnValue(base);
    const clock = (text: string) => new Date(`2026-12-08T${text}Z`).toISOString();
    const row = (seq: string, kind: Event["kind"], start: string, end: string, body: Event["body"],
      before: number | null = null, turnId: string | null = "provider-turn"): Event => ({
      ...event(seq, kind, 0, 0, body, turnId), started_at: clock(start), ended_at: clock(end),
      ...(before === null ? {} : { before_pickup_id: before }),
    });
    const input = (seq: string, start: string, text: string, inbound: number) => row(seq, "input", start, start, {
      type: "input", text, source: "user", inbound_id: inbound, browser_send_id: `send-${inbound}`,
    }, null, null);
    const reply = (seq: string, start: string, end: string, text: string, created: string, before: number | null = null) =>
      row(seq, "reply", start, end, { type: "reply", text, user_facing: true, created_at: clock(created) }, before);
    const items = [
      { ...opener, started_at: clock("03:27:10.970"), ended_at: clock("03:27:10.970") },
      input("9386", "03:39:52.222", "QA trajectories?", 616530),
      row("9387", "reasoning", "03:39:52.381", "03:40:05.983", { type: "reasoning", text: "Look up the QA trajectories." }),
      row("9393", "reasoning", "03:40:24.700", "03:40:24.784", { type: "reasoning", text: "Check PR CI before answering." }),
      row("9394", "tool_call", "03:40:24.784", "03:40:36.364", { type: "tool_call", text: "schedule", source: "command" }),
      input("9395", "03:41:35.304", "demos folder?", 616539),
      row("9396", "tool_result", "03:40:36.364", "03:41:43.347", { type: "tool_result", text: "background task" }, 616539),
      row("9397", "reasoning", "03:41:43.347", "03:41:43.394", { type: "reasoning", text: "Answer all six." }, 616539),
      reply("9398", "03:41:43.394", "03:41:43.402", "A1: six QA trajectories", "03:40:36", 616539),
      row("9399", "reasoning", "03:41:43.402", "03:42:15.197", { type: "reasoning", text: "Inventory demo PRs." }),
      reply("9416", "03:43:49.708", "03:44:39.985", "A2: six demo PRs", "03:43:49"),
    ];
    const store = makeTimelineStore();
    store.acceptPage({
      ...page(items, "9416"), active_turn_started_at: clock("03:27:10.970"), server_now: clock("03:44:40"),
    }, "tail");
    render(view(store));
    expect(order(store)).toEqual([
      "QA trajectories?", "Look up the QA trajectories.", "Check PR CI before answering.", "schedule",
      "background task", "Answer all six.", "A1: six QA trajectories", "demos folder?",
      "Inventory demo PRs.", "A2: six demo PRs",
    ]);
    const primary = Array.from(document.querySelectorAll('[data-testid="user-message-bubble"], [data-testid="agent-message-prose"]'))
      .map((node) => node.textContent);
    expect(primary).toEqual(["QA trajectories?", "A1: six QA trajectories", "demos folder?", "A2: six demo PRs"]);
    const shown = store.snapshot().items
      .filter((item) => item.kind === "inbound_chat" || item.kind === "agent_chat")
      .map((item) => Date.parse(item.created_at ?? item.started_at ?? ""));
    expect(shown).toEqual([...shown].sort((a, b) => a - b));
    expect(screen.getAllByTestId("turn-toggle")).toHaveLength(2);
  });

  it.each([
    ["with browser sends", true],
    ["without browser sends", false],
  ] as const)("replays agent 2697 at 18:56:50: Worked above the steer, Working below it %s", (_label, sent) => {
    const clock = (text: string) => new Date(`2026-12-08T${text}Z`).toISOString();
    const nowAt = vi.spyOn(Date, "now").mockReturnValue(Date.parse(clock("10:56:50.500")));
    const row = (seq: string, kind: Event["kind"], start: string, end: string, body: Event["body"],
      before: number | null = null): Event => ({
      ...event(seq, kind, 0, 0, body, kind === "input" ? null : "provider-turn"),
      started_at: clock(start), ended_at: clock(end), ...(before === null ? {} : { before_pickup_id: before }),
    });
    const input = (seq: string, start: string, text: string, inbound: number) => row(seq, "input", start, start, {
      type: "input", text, source: "user", inbound_id: inbound, ...(sent ? { browser_send_id: `web-send:${inbound}` } : {}),
    });
    const tool = (seq: string, start: string, end: string, text: string, before: number | null = null) =>
      row(seq, "tool_call", start, end, { type: "tool_call", text, source: "command" }, before);
    const output = (seq: string, start: string, end: string, text: string, before: number | null = null) =>
      row(seq, "tool_result", start, end, { type: "tool_result", text }, before);
    const think = (seq: string, start: string, end: string, text: string, before: number | null = null) =>
      row(seq, "reasoning", start, end, { type: "reasoning", text }, before);
    const opened = clock("10:50:48.831");
    const sealedBy185650 = [
      input("11042", "10:50:48.758", "frontend walkthrough", 616832),
      row("11043", "turn_opened", "10:50:48.831", "10:50:48.831", null),
      think("11044", "10:50:48.831", "10:51:16.924", "Frontend reports a crash."),
      tool("11045", "10:51:16.924", "10:51:16.930", "mkdir -p walkthrough"),
      output("11084", "10:53:36.850", "10:53:41.874", "ls output"),
      tool("11098", "10:54:48.963", "10:54:55.904", "view screenshot"),
      output("11101", "10:54:55.916", "10:54:55.923", "step error"),
      input("11103", "10:56:31.108", "delete stale data", 616836),
      think("11104", "10:56:31.550", "10:56:39.841", "Visual evidence from the captures.", 616836),
      tool("11105", "10:56:39.841", "10:56:39.849", "meiva prompt", 616836),
      output("11106", "10:56:39.849", "10:56:42.761", "prompt sent", 616836),
    ];
    const store = makeTimelineStore();
    store.acceptPage({
      ...page(sealedBy185650, "11106"), active_turn_started_at: opened, server_now: clock("10:56:50.500"),
    }, "tail");
    const { rerender } = render(view(store));
    expect(order(store).slice(-2)).toEqual(["prompt sent", "delete stale data"]);
    expect(screen.getAllByTestId("turn-toggle").map((node) => node.textContent)).toEqual(["Worked for 5m 42s"]);
    expect(below(screen.getByTestId("turn-toggle"), bubble("delete stale data"))).toBe(true);
    const pending = screen.getAllByTestId("pending-live-activity-window");
    expect(pending.map((node) => node.textContent)).toEqual(["Working for 19s"]);
    expect(below(bubble("delete stale data"), pending[0])).toBe(true);

    nowAt.mockReturnValue(Date.parse(clock("10:57:08.500")));
    store.acceptPage({
      ...page([think("11107", "10:56:42.761", "10:57:08.184", "Discovered stale records.")], "11107"),
      active_turn_started_at: opened,
    }, "after");
    rerender(view(store));
    expect(order(store).slice(-2)).toEqual(["delete stale data", "Discovered stale records."]);
    expect(screen.queryByTestId("pending-live-activity-window")).toBeNull();
    const toggles = screen.getAllByTestId("turn-toggle");
    expect(toggles.map((node) => node.textContent)).toEqual(["Worked for 5m 42s", "Working for 37s"]);
    expect(below(toggles[0], bubble("delete stale data")) && below(bubble("delete stale data"), toggles[1])).toBe(true);
  });

  it.each([
    ["context", true],
    ["other-context", false],
  ])("moves a row before its recorded pickup only in its scope (%s)", (context, before) => {
    const store = makeTimelineStore();
    const response = {
      ...event("5", "reply", -18, -16, { type: "reply", text: "old reply", user_facing: true }),
      context_id: context, started_at: null, ended_at: null, before_pickup_id: 2,
    };
    store.acceptPage(page([pickup, response], "5", false), "tail");
    const ids = store.snapshot().items.map((item) => item.item_id);
    expect(ids).toEqual(before ? ["row-5", "row-4"] : ["row-4", "row-5"]);
  });

  it("keeps a finished turn's duration and uses the actual opening of a subsequent turn", () => {
    vi.spyOn(Date, "now").mockReturnValue(now);
    const store = makeTimelineStore();
    const earlier = event("2", "reasoning", -1200, -15, { type: "reasoning", text: "previous turn" });
    const ended = event("3", "turn_ended", -15, -15, null);
    const firstPickup = event("4", "input", -12, -12, {
      type: "input", text: "first message", source: "user", inbound_id: 2,
    }, null);
    const secondPickup = event("5", "input", -10, -10, {
      type: "input", text: "second message", source: "user", inbound_id: 3,
    }, null);
    const next = event("6", "turn_opened", -2, -2, null, "next-turn");
    store.acceptPage({
      ...page([opener, earlier, ended, firstPickup, secondPickup, next], "6"),
      active_turn_id: "next-turn", active_turn_started_at: at(-2),
    }, "tail");
    render(view(store));
    expect(screen.getAllByTestId("user-message-bubble").map((row) => row.textContent)).toEqual([
      "first message", "second message",
    ]);
    expect(screen.getByTestId("turn-toggle").textContent).toBe("Worked for 19m 45s");
    expect(screen.getByTestId("pending-live-activity-window").textContent).toBe("Working for 2s");
  });
});

it("preserves wall-clock work across adjacent turns without a visible separator", () => {
  const aOpened = "2026-12-05T02:00:02.298Z";
  const aEnded = "2026-12-05T02:00:18.122Z";
  const bOpened = "2026-12-05T02:54:51.983Z";
  const bEnded = "2026-12-05T02:56:05.929Z";
  const boundary = (item_id: string, runtimeTurnBoundary: "turn_opened" | "turn_ended", at: string) => ({
    ...makeItem({ item_id, kind: "system_marker", payload: "", started_at: at, ended_at: at }),
    runtimeTurnBoundary,
  });
  const work = [
    boundary("a-open", "turn_opened", aOpened),
    makeItem({ item_id: "a-work", kind: "agent_reasoning", payload: "first turn", started_at: aOpened, ended_at: aEnded }),
    boundary("a-end", "turn_ended", aEnded),
    boundary("b-open", "turn_opened", bOpened),
    makeItem({ item_id: "b-work", kind: "agent_reasoning", payload: "second turn", started_at: bOpened, ended_at: bEnded }),
  ];
  vi.spyOn(Date, "now").mockReturnValue(Date.parse(bEnded));
  const { rerender } = render(<TimelineView items={work} turnActive />);
  expect(screen.getByTestId("turn-toggle").textContent).toBe("Working for 56m 3s");
  rerender(<TimelineView items={[...work, boundary("b-end", "turn_ended", bEnded)]} />);
  expect(screen.getByTestId("turn-toggle").textContent).toBe("Worked for 56m 3s");
});
