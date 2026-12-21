import { screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { ChatMarkdownMock, ScrollAreaMock, cleanupTimelineTest, makeItem, render } from "../view/timeline-test-mock";
import { TimelineView } from "..";
import { groupTimelineSegments } from "./segments";

vi.mock("@/components/content/markdown", () => ({ ChatMarkdown: ChatMarkdownMock }));
vi.mock("@/components/ui/scroll-area", () => ({ ScrollArea: ScrollAreaMock }));
afterEach(() => {
  vi.restoreAllMocks();
  cleanupTimelineTest();
});

it("preserves wall-clock work across adjacent turns without a visible separator", () => {
  const aOpened = "2026-12-05T02:00:02.298Z";
  const aEnded = "2026-12-05T02:00:18.122Z";
  const bOpened = "2026-12-05T02:54:51.983Z";
  const bEnded = "2026-12-05T02:56:05.929Z";
  const boundary = (item_id: string, runtimeTurnBoundary: "turn_opened" | "turn_ended", at: string) => ({
    ...makeItem({ item_id, kind: "system_note", payload: "", started_at: at, ended_at: at }),
    runtimeTurnBoundary,
  });
  const work = [
    boundary("a-open", "turn_opened", aOpened),
    makeItem({ item_id: "a-work", kind: "reasoning", payload: "first turn", started_at: aOpened, ended_at: aEnded }),
    boundary("a-end", "turn_ended", aEnded),
    boundary("b-open", "turn_opened", bOpened),
    makeItem({ item_id: "b-work", kind: "reasoning", payload: "second turn", started_at: bOpened, ended_at: bEnded }),
  ];
  vi.spyOn(Date, "now").mockReturnValue(Date.parse(bEnded));
  const { rerender } = render(<TimelineView items={work} turnActive />);
  expect(screen.getByTestId("turn-toggle").textContent).toBe("Working for 56m 3s");
  rerender(<TimelineView items={[...work, boundary("b-end", "turn_ended", bEnded)]} />);
  expect(screen.getByTestId("turn-toggle").textContent).toBe("Worked for 56m 3s");
});

it("closes a host work segment before an intermediate public agent_chat output while keeping trailing work active", () => {
  const startedAt = "2026-12-20T16:38:26Z";
  const w1End = "2026-12-20T16:38:30Z";
  const w2End = "2026-12-20T16:38:36Z";
  const answerAt = "2026-12-20T16:38:37Z";
  const w3Start = "2026-12-20T16:38:38Z";
  const hostTurn = { id: "host-live:a:0:323", active: true, startedAt, endedAt: null };
  const items = [
    {
      ...makeItem({
        item_id: "host-live:a:0:323:0",
        kind: "user_message",
        source: "user",
        payload: "Long task",
        created_at: startedAt,
      }),
      hostWorkTurn: hostTurn,
    },
    {
      ...makeItem({
        item_id: "host-live:a:0:323:work:w1",
        kind: "tool_call",
        payload: "step 1",
        started_at: startedAt,
        ended_at: w1End,
      }),
      hostWorkTurn: hostTurn,
    },
    {
      ...makeItem({
        item_id: "host-live:a:0:323:work:w2",
        kind: "tool_call_output",
        payload: "result 1",
        started_at: w1End,
        ended_at: w2End,
      }),
      hostWorkTurn: hostTurn,
    },
    makeItem({
      item_id: "host-live:a:0:323:work:pub",
      kind: "assistant_message",
      payload: "Intermediate update",
      reply_mode: "naive",
      created_at: answerAt,
    }),
    {
      ...makeItem({
        item_id: "host-live:a:0:323:work:w3",
        kind: "tool_call",
        payload: "step 2",
        started_at: w3Start,
        ended_at: null,
      }),
      hostWorkTurn: hostTurn,
    },
  ];

  const groups = groupTimelineSegments(items);
  expect(groups.map(({ kind }) => kind)).toEqual(["single", "turn", "single", "turn"]);
  expect(groups[1]).toMatchObject({
    kind: "turn",
    hostActive: false,
    summary: { startedAtMs: Date.parse(startedAt), endedAtMs: Date.parse(w2End) },
  });
  expect(groups[3]).toMatchObject({
    kind: "turn",
    hostActive: true,
    summary: { startedAtMs: Date.parse(startedAt), endedAtMs: null },
  });

  vi.spyOn(Date, "now").mockReturnValue(Date.parse("2026-12-20T16:38:45Z"));
  render(<TimelineView items={items} turnActive />);
  expect(screen.getAllByTestId("turn-toggle").map((el) => el.textContent)).toEqual([
    "Worked for 10s",
    "Working for 19s",
  ]);
});

it("merges attachedRunning into a trailing work block instead of rendering Worked followed by Working", () => {
  const startedAt = "2026-12-21T08:00:00Z";
  const endedAt = "2026-12-21T08:00:05Z";
  const items = [
    makeItem({ item_id: "u1", kind: "user_message", source: "user", payload: "Run check" }),
    makeItem({ item_id: "r1", kind: "reasoning", payload: "Checking", started_at: startedAt, ended_at: endedAt }),
    makeItem({ item_id: "t1", kind: "tool_call", payload: "pytest", started_at: endedAt, ended_at: endedAt }),
    makeItem({ item_id: "n1", kind: "system_note", payload: "step note", started_at: endedAt, ended_at: endedAt }),
  ];
  vi.spyOn(Date, "now").mockReturnValue(Date.parse("2026-12-21T08:00:12Z"));

  const { rerender } = render(<TimelineView items={items} attachedRunning turnActive={false} />);
  expect(screen.getAllByTestId("turn-toggle")).toHaveLength(1);
  expect(screen.getByTestId("turn-toggle").textContent).toBe("Working for 12s");
  expect(screen.queryByText(/Worked/)).toBeNull();
  expect(screen.queryByTestId("pending-live-activity-window")).toBeNull();

  // Production live-conversation passes both turnActive and attachedRunning.
  rerender(<TimelineView items={items} attachedRunning turnActive />);
  expect(screen.getAllByTestId("turn-toggle")).toHaveLength(1);
  expect(screen.getByTestId("turn-toggle").textContent).toBe("Working for 12s");
  expect(screen.queryByText(/Worked/)).toBeNull();
  expect(screen.queryByTestId("pending-live-activity-window")).toBeNull();

  // Once idle, the trailing work block settles cleanly to Worked.
  rerender(<TimelineView items={items} attachedRunning={false} turnActive={false} />);
  expect(screen.getByTestId("turn-toggle").textContent).toBe("Worked for 5s");
  expect(screen.queryByTestId("pending-live-activity-window")).toBeNull();
});

it("keeps untimed trailing work block as plain Working when attachedRunning without fabricating elapsed time", () => {
  const olderAt = "2026-12-21T07:00:00Z";
  const items = [
    makeItem({ item_id: "u1", kind: "user_message", source: "user", payload: "Check", started_at: olderAt }),
    makeItem({ item_id: "r1", kind: "reasoning", payload: "No timestamps yet", started_at: null, ended_at: null }),
  ];
  vi.spyOn(Date, "now").mockReturnValue(Date.parse("2026-12-21T08:00:00Z"));

  render(<TimelineView items={items} attachedRunning turnActive activeTurnStartedAt={olderAt} />);
  expect(screen.getAllByTestId("turn-toggle")).toHaveLength(1);
  expect(screen.getByTestId("turn-toggle").textContent).toBe("Working");
  expect(screen.queryByTestId("pending-live-activity-window")).toBeNull();
});

it("does not mount PendingLiveActivityWindow beneath a closed host work block when attachedRunning", () => {
  const startedAt = "2026-12-21T08:00:00Z";
  const endedAt = "2026-12-21T08:00:04Z";
  const closedHostTurn = { id: "host-closed:1", active: false, startedAt, endedAt };
  const items = [
    {
      ...makeItem({ item_id: "u1", kind: "user_message", source: "user", payload: "Task", created_at: startedAt }),
      hostWorkTurn: closedHostTurn,
    },
    {
      ...makeItem({ item_id: "t1", kind: "tool_call", payload: "done", started_at: startedAt, ended_at: endedAt }),
      hostWorkTurn: closedHostTurn,
    },
  ];

  render(<TimelineView items={items} attachedRunning turnActive={false} />);
  expect(screen.getByTestId("turn-toggle").textContent).toBe("Worked for 4s");
  expect(screen.queryByTestId("pending-live-activity-window")).toBeNull();
});

it.each([
  ["empty timeline", []],
  ["trailing user_message", [makeItem({ item_id: "u1", kind: "user_message", source: "user", payload: "Hello", started_at: "2026-12-21T07:00:00Z" })]],
  ["trailing assistant_message", [makeItem({ item_id: "a1", kind: "assistant_message", payload: "Update", reply_mode: "naive", started_at: "2026-12-21T07:00:00Z" })]],
])("renders PendingLiveActivityWindow without timer for %s when attachedRunning", (_label, items) => {
  vi.spyOn(Date, "now").mockReturnValue(Date.parse("2026-12-21T08:00:00Z"));
  render(<TimelineView items={items} attachedRunning turnActive={false} />);
  expect(screen.queryByTestId("turn-toggle")).toBeNull();
  expect(screen.getByTestId("pending-live-activity-window").textContent).toBe("Working");
});

it("keeps pending user_message items in the trailing tail without splitting running or finished turns", () => {
  const user1 = makeItem({ item_id: "inbox:1", kind: "user_message", source: "user", payload: "User 1", status: "completed", inbound_id: 1 });
  const pending2 = makeItem({ item_id: "inbox:2", kind: "user_message", source: "user", payload: "User 2", status: "pending", inbound_id: 2 });
  const work1 = makeItem({ item_id: "w1", kind: "reasoning", payload: "step 1", status: "streaming", started_at: "2026-12-21T08:00:00Z" });
  const work1b = makeItem({ item_id: "w2", kind: "reasoning", payload: "step 2", status: "completed", started_at: "2026-12-21T08:00:01Z", ended_at: "2026-12-21T08:00:02Z" });
  const reply1 = makeItem({ item_id: "a1", kind: "assistant_message", payload: "Assistant 1", reply_mode: "naive", status: "completed" });

  // While Turn 1 is still streaming, pending User 2 stays below Working 1 with no duplicate spinner.
  const streamingItems = [user1, pending2, work1];
  const streamingGroups = groupTimelineSegments(streamingItems);
  expect(streamingGroups.map((g) => g.kind === "turn" ? "turn" : g.member.item.item_id)).toEqual([
    "inbox:1",
    "turn",
    "inbox:2",
  ]);
  const { container, rerender } = render(<TimelineView items={streamingItems} turnActive attachedRunning />);
  expect(screen.getAllByTestId("turn-toggle")).toHaveLength(1);
  expect(screen.getByTestId("turn-toggle").textContent).toContain("Working");
  expect(screen.queryByTestId("pending-live-activity-window")).toBeNull();
  expect([...container.querySelectorAll<HTMLElement>("[data-item-id]")].map((el) => el.dataset.itemId)).toEqual([
    "inbox:1",
    "w1",
    "inbox:2",
  ]);

  // Once Turn 1 finishes, pending User 2 renders after Assistant 1 with the waiting ring beneath it.
  rerender(<TimelineView items={[user1, pending2, { ...work1, status: "completed" }, work1b, reply1]} turnActive attachedRunning={false} />);
  expect(screen.getAllByTestId("turn-toggle")).toHaveLength(1);
  expect(screen.getByTestId("turn-toggle").textContent).toContain("Worked");
  expect(screen.getByTestId("pending-live-activity-window").textContent).toContain("Working");
  expect([...container.querySelectorAll<HTMLElement>("[data-item-id]")].map((el) => el.dataset.itemId)).toEqual([
    "inbox:1",
    "w1",
    "a1",
    "inbox:2",
  ]);

  // After promotion to authoritative seq after Assistant 1, order stays identical with zero duplicates.
  const completed2 = { ...pending2, status: "completed" as const };
  rerender(<TimelineView items={[user1, { ...work1, status: "completed" }, work1b, reply1, completed2]} turnActive={false} attachedRunning={false} />);
  expect([...container.querySelectorAll<HTMLElement>("[data-item-id]")].map((el) => el.dataset.itemId)).toEqual([
    "inbox:1",
    "w1",
    "a1",
    "inbox:2",
  ]);
});

it("renders live Working for Xs and settled Worked for Xs for Bridge items with authoritative timing", () => {
  vi.spyOn(Date, "now").mockReturnValue(Date.parse("2026-12-21T18:00:16Z"));
  const prompt = makeItem({
    item_id: "inbox:321",
    kind: "user_message",
    source: "user",
    payload: "Check timing",
    status: "completed",
  });
  const reasoning = makeItem({
    item_id: "br:abc:main:agy:1:h2.0.0",
    kind: "reasoning",
    payload: "Thinking",
    status: "completed",
    started_at: "2026-12-21T18:00:06+00:00",
    ended_at: null,
  });
  const toolCall = makeItem({
    item_id: "br:abc:main:agy:1:h2.2.0",
    kind: "tool_call",
    source: "run_command",
    payload: '{"CommandLine":"ls"}',
    status: "completed",
    started_at: "2026-12-21T18:00:06+00:00",
    ended_at: null,
  });
  const toolOutput = makeItem({
    item_id: "br:abc:main:agy:1:h3.0.0",
    kind: "tool_call_output",
    payload: "ok",
    status: "completed",
    started_at: "2026-12-21T18:00:25+00:00",
    ended_at: "2026-12-21T18:00:36+00:00",
  });
  const reply = makeItem({
    item_id: "br:abc:main:agy:1:h4.1.0",
    kind: "assistant_message",
    payload: "Done.",
    reply_mode: "bridge",
    status: "completed",
  });

  const { rerender } = render(<TimelineView items={[prompt, reasoning, toolCall]} turnActive attachedRunning />);
  expect(screen.getByTestId("turn-toggle").textContent).toBe("Working for 10s");

  rerender(<TimelineView items={[prompt, reasoning, toolCall, toolOutput, reply]} turnActive={false} attachedRunning={false} />);
  expect(screen.getByTestId("turn-toggle").textContent).toBe("Worked for 30s");
});
