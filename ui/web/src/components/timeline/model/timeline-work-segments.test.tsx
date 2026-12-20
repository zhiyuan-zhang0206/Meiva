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
        kind: "inbound_chat",
        source: "user",
        payload: "Long task",
        created_at: startedAt,
      }),
      hostWorkTurn: hostTurn,
    },
    {
      ...makeItem({
        item_id: "host-live:a:0:323:work:w1",
        kind: "agent_code",
        payload: "step 1",
        started_at: startedAt,
        ended_at: w1End,
      }),
      hostWorkTurn: hostTurn,
    },
    {
      ...makeItem({
        item_id: "host-live:a:0:323:work:w2",
        kind: "code_output",
        payload: "result 1",
        started_at: w1End,
        ended_at: w2End,
      }),
      hostWorkTurn: hostTurn,
    },
    makeItem({
      item_id: "host-live:a:0:323:work:pub",
      kind: "agent_chat",
      payload: "Intermediate update",
      user_facing: true,
      created_at: answerAt,
    }),
    {
      ...makeItem({
        item_id: "host-live:a:0:323:work:w3",
        kind: "agent_code",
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
