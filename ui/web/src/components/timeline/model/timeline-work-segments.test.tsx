import { fireEvent, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { defaultMarkdownChunk } from "@/components/content/chat-markdown/markdown-source";
import type { RuntimeTimelinePage } from "@/lib/contracts/types";
import { RuntimeTimelinePool } from "@/lib/timeline/runtime-timeline-pool";

import { ChatMarkdownMock, ScrollAreaMock, cleanupTimelineTest, makeItem, render } from "../view/timeline-test-mock";
import { TimelineView } from "..";

type TimelineStore = NonNullable<ReturnType<RuntimeTimelinePool["peekStore"]>>;

function makeTimelineStore(classifyMarkdownMetadata?: (content: string) => boolean): TimelineStore {
  const pool = new RuntimeTimelinePool(
    { getRuntimeTimeline: () => Promise.reject(new Error("page supplied by test")) },
    Date.now,
    undefined,
    classifyMarkdownMetadata,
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

  it("keeps a late draft and its later seal in the work block before steering", () => {
    vi.spyOn(Date, "now").mockReturnValue(now);
    const store = makeTimelineStore();
    const earlier = event("2", "reasoning", -1200, -9, { type: "reasoning", text: "earlier reasoning" });
    store.acceptPage(page([earlier], "2"), "tail");
    store.draft({
      role: "timeline_draft", agent_id: 42, epoch: 0, context_id: "context",
      turn_id: "provider-turn", block_id: "block-5", kind: "tool_call", delta_seq: "1",
      op: "replace", text: "pre-pickup command", source: "command", started_at: at(-9), ended_at: null,
    });
    const { rerender } = render(view(store));
    expect(screen.getAllByTestId("turn-toggle")).toHaveLength(1);
    store.acceptPage(page([pickup], "4"), "after");
    rerender(view(store));
    expect(screen.getAllByTestId("turn-toggle")).toHaveLength(1);
    expect(screen.getByTestId("turn-toggle").textContent).toContain("Worked for");
    const command = event("5", "tool_call", -9, -2, {
      type: "tool_call", text: "pre-pickup command", source: "command",
    });
    store.acceptPage({ ...page([command], "5"), fence: ["block-5"] }, "after");
    rerender(view(store));
    expect(screen.getAllByTestId("turn-toggle")).toHaveLength(1);
    expect(screen.getByTestId("user-message-bubble").textContent).toBe("steer now");
    fireEvent.click(screen.getByTestId("turn-toggle"));
    expect(document.querySelector('[data-item-id="row-5"]')).not.toBeNull();
  });

  it("starts a fresh clock after steering even when older work seals after pickup", () => {
    vi.spyOn(Date, "now").mockReturnValue(now);
    const store = makeTimelineStore();
    const earlier = event("5", "reasoning", -1200, -10, { type: "reasoning", text: "old work recovered later" });
    store.acceptPage(page([opener, pickup, earlier], "5"), "tail");
    const { rerender } = render(view(store));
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

  it.each([
    ["old reply", true],
    ["[unused]: https://example.com\n\nVisible before steer", true],
    ["<!-- hidden before steer -->", false],
  ])("uses rendered visibility when ordering a witnessed completed reply %s", async (payload, visibleBefore) => {
    const { isMarkdownMetadataOnly } = await defaultMarkdownChunk.load();
    const store = makeTimelineStore(isMarkdownMetadataOnly);
    const older = event("2", "reasoning", -25, -19, { type: "reasoning", text: "old work" });
    store.acceptPage(page([opener, older], "2"), "tail");
    store.draft({
      role: "timeline_draft", agent_id: 42, epoch: 0, context_id: "context",
      turn_id: "provider-turn", block_id: "reply-block", kind: "reply", delta_seq: "1",
      op: "replace", text: `MEIVA_DISPLAY_TO_USER\n${payload}`, started_at: at(-18), ended_at: at(-16), done: true,
    });
    const between = event("3", "reasoning", -15, -5, { type: "reasoning", text: "work after reply" });
    store.acceptPage(page([between, pickup], "4"), "after");
    const content = () => store.snapshot().items.map((item) => item.payload).filter(Boolean);
    expect(content().indexOf(payload) < content().indexOf("steer now")).toBe(visibleBefore);
    const sealedText = visibleBefore ? payload : "First visible after steering";
    const reply = { ...event("5", "reply", -18, -16, {
      type: "reply", text: sealedText, user_facing: true,
    }), block_id: "reply-block" };
    store.acceptPage({ ...page([reply], "5"), fence: ["reply-block"] }, "after");
    expect(content()).toEqual(visibleBefore
      ? ["old work", payload, "work after reply", "steer now"]
      : ["old work", "work after reply", "steer now", sealedText]);
  });

  it("keeps the same work sections on a fresh tail when a late reply carries durable pickup evidence", () => {
    vi.spyOn(Date, "now").mockReturnValue(now);
    const store = makeTimelineStore();
    const first = event("2", "reasoning", -25, -19, { type: "reasoning", text: "old work" });
    const second = event("3", "reasoning", -15, -5, { type: "reasoning", text: "work after reply" });
    const reply = { ...event("5", "reply", -18, -16, {
      type: "reply", text: "same reply", user_facing: true,
    }), reply_before_pickup_id: 2 };
    const after = event("6", "reasoning", -2, -1, { type: "reasoning", text: "work after pickup" });
    const unrelated = event("7", "reply", -18, -16, {
      type: "reply", text: "same reply", user_facing: true,
    });
    store.acceptPage(page([opener, first, second, pickup, reply, after, unrelated], "7"), "tail");
    render(view(store));
    expect(store.snapshot().items.filter((item) => item.payload).map((item) => item.item_id)).toEqual([
      "row-2", "row-5", "row-3", "row-4", "row-6", "row-7",
    ]);
    expect(screen.getAllByTestId("turn-toggle")).toHaveLength(3);
  });

  it.each([
    ["context", true],
    ["other-context", false],
  ])("moves an untimed reply using exact pickup evidence only in its scope (%s)", (context, before) => {
    const store = makeTimelineStore();
    const response = {
      ...event("5", "reply", -18, -16, { type: "reply", text: "old reply", user_facing: true }),
      context_id: context, started_at: null, ended_at: null, reply_before_pickup_id: 2,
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
