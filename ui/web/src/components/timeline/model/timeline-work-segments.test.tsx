import { screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { ChatMarkdownMock, ScrollAreaMock, cleanupTimelineTest, makeItem, render } from "../view/timeline-test-mock";
import { TimelineView } from "..";

vi.mock("@/components/content/markdown", () => ({ ChatMarkdown: ChatMarkdownMock }));
vi.mock("@/components/ui/scroll-area", () => ({ ScrollArea: ScrollAreaMock }));
afterEach(() => {
  vi.restoreAllMocks();
  cleanupTimelineTest();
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
