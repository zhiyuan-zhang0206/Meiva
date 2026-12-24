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

it("keeps a running trailing work block live instead of rendering Worked followed by Working", () => {
  const startedAt = "2026-12-21T08:00:00Z";
  const endedAt = "2026-12-21T08:00:05Z";
  const items = [
    makeItem({ item_id: "u1", kind: "user_message", source: "user", payload: "Run check", created_at: startedAt }),
    makeItem({ item_id: "r1", kind: "reasoning", payload: "Checking", started_at: startedAt, ended_at: endedAt }),
    makeItem({ item_id: "t1", kind: "tool_call", payload: "pytest", started_at: endedAt, ended_at: endedAt }),
    makeItem({ item_id: "n1", kind: "system_note", payload: "step note", started_at: endedAt, ended_at: endedAt }),
  ];
  vi.spyOn(Date, "now").mockReturnValue(Date.parse("2026-12-21T08:00:12Z"));

  const { rerender } = render(<TimelineView items={items} turnActive />);
  expect(screen.getAllByTestId("turn-toggle")).toHaveLength(1);
  expect(screen.getByTestId("turn-toggle").textContent).toBe("Working for 12s");
  expect(screen.queryByText(/Worked/)).toBeNull();
  expect(screen.queryByTestId("pending-live-activity-window")).toBeNull();

  // Once idle, the trailing work block settles cleanly to Worked.
  rerender(<TimelineView items={items} turnActive={false} />);
  expect(screen.getByTestId("turn-toggle").textContent).toBe("Worked for 5s");
  expect(screen.queryByTestId("pending-live-activity-window")).toBeNull();
});

it("counts a trailing work block without a message or a timed step from the turn's start, and only once it is known", () => {
  const turnStart = "2026-12-21T07:59:30Z";
  const items = [
    makeItem({ item_id: "r1", kind: "reasoning", payload: "No timestamps yet", started_at: null, ended_at: null }),
  ];
  vi.spyOn(Date, "now").mockReturnValue(Date.parse("2026-12-21T08:00:00Z"));

  const { rerender } = render(<TimelineView items={items} turnActive />);
  expect(screen.getByTestId("turn-toggle").textContent).toBe("Working");
  rerender(<TimelineView items={items} turnActive activeTurnStartedAt={turnStart} />);
  expect(screen.getAllByTestId("turn-toggle")).toHaveLength(1);
  expect(screen.getByTestId("turn-toggle").textContent).toBe("Working for 30s");
  expect(screen.queryByTestId("pending-live-activity-window")).toBeNull();
});

it("does not count from the first loaded step while the message above it is not loaded", () => {
  vi.spyOn(Date, "now").mockReturnValue(Date.parse("2026-12-21T08:10:00Z"));
  const at = (time: string) => `2026-12-21T${time}Z`;
  const message = makeItem({ item_id: "u1", kind: "user_message", source: "user", payload: "Go", created_at: at("08:00:00") });
  const step = makeItem({ item_id: "t1", kind: "tool_call", payload: "ls", started_at: at("08:09:00"), ended_at: at("08:09:30") });
  const reply = makeItem({ item_id: "a1", kind: "assistant_message", payload: "Done", reply_mode: "naive", created_at: at("08:09:40") });
  const label = () => screen.getByTestId("turn-toggle").textContent;

  const { rerender } = render(<TimelineView items={[step, reply]} hasMoreOlder />);
  expect(label()).toBe("Worked");
  rerender(<TimelineView items={[message, step, reply]} hasMoreOlder />);
  expect(label()).toBe("Worked for 9m 40s");

  cleanupTimelineTest();
  const live = render(<TimelineView items={[step]} hasMoreOlder turnActive activeTurnStartedAt={at("08:00:02")} />);
  expect(label()).toBe("Working for 9m 58s");
  live.rerender(<TimelineView items={[message, step]} hasMoreOlder turnActive activeTurnStartedAt={at("08:00:02")} />);
  expect(label()).toBe("Working for 10m");
});

const failure = makeItem({ item_id: "n1", kind: "system_note", source: "status:failed", payload: "The turn failed" });
it.each([
  ["an empty timeline", []],
  ["a user_message", [makeItem({ item_id: "u1", kind: "user_message", source: "user", payload: "Hello", created_at: "2026-12-21T07:59:56Z" })]],
  ["a failure note", [failure]],
])("shows one Working row below %s while the agent runs", (_label, items) => {
  vi.spyOn(Date, "now").mockReturnValue(Date.parse("2026-12-21T08:00:00Z"));
  const { container } = render(<TimelineView items={items} turnActive activeTurnStartedAt="2026-12-21T07:59:56Z" />);
  expect(container.querySelectorAll("[data-live-activity-window]")).toHaveLength(1);
  expect(screen.getByTestId("pending-live-activity-window").textContent).toBe("Working for 4s");
});

it.each([true, false])("shows no Working row below a reply (streaming: %s) until the agent has a new step", (streaming) => {
  const reply = {
    ...makeItem({ item_id: "a1", kind: "assistant_message", payload: "Update", reply_mode: "naive" }),
    partial: streaming ? true : undefined,
  };
  const { container, rerender } = render(<TimelineView items={[reply]} turnActive />);
  expect(container.querySelector("[data-live-activity-window]")).toBeNull();
  const step = makeItem({ item_id: "r2", kind: "reasoning", payload: "Next", started_at: "2026-12-21T07:00:00Z" });
  rerender(<TimelineView items={[reply, step]} turnActive />);
  expect(container.querySelectorAll("[data-live-activity-window]")).toHaveLength(1);
});

it("renders live Working for Xs and settled Worked for Xs for Bridge items with authoritative timing", () => {
  vi.spyOn(Date, "now").mockReturnValue(Date.parse("2026-12-21T18:00:16Z"));
  const prompt = makeItem({
    item_id: "inbox:321",
    kind: "user_message",
    source: "user",
    payload: "Check timing",
    created_at: "2026-12-21T18:00:04+00:00",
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
    created_at: "2026-12-21T18:00:36+00:00",
  });

  const { rerender } = render(<TimelineView items={[prompt, reasoning, toolCall]} turnActive />);
  expect(screen.getByTestId("turn-toggle").textContent).toBe("Working for 12s");

  rerender(<TimelineView items={[prompt, reasoning, toolCall, toolOutput, reply]} turnActive={false} />);
  expect(screen.getByTestId("turn-toggle").textContent).toBe("Worked for 32s");
});
