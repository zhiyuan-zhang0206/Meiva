import { fireEvent, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ChatMarkdownMock, ScrollAreaMock, cleanupTimelineTest, makeItem, render } from "./timeline-test-mock";
vi.mock("@/components/content/markdown", () => ({ ChatMarkdown: ChatMarkdownMock }));
vi.mock("@/components/ui/scroll-area", () => ({ ScrollArea: ScrollAreaMock }));
import { TimelineView } from "..";
afterEach(cleanupTimelineTest);

describe("Settled turn expansion keeps non-chat child blocks collapsed", () => {
  const turnToggle = () => screen.getByTestId("turn-toggle");
  it("keeps a child's manual expansion across the parent's collapse and re-expand", () => {
    render(
      <TimelineView
        items={[
          makeItem({ item_id: "1.0", kind: "reasoning", payload: "hidden thought" }),
          makeItem({ item_id: "1.1", kind: "tool_call", payload: "print('code')" }),
        ]}
      />,
    );
    fireEvent.click(turnToggle());
    fireEvent.click(screen.getAllByTestId("card-toggle")[0]);
    expect(screen.getByText("hidden thought")).toBeTruthy();
    fireEvent.click(turnToggle());
    expect(screen.queryByTestId("card-toggle")).toBeNull();
    fireEvent.click(turnToggle());
    expect(screen.getByText("hidden thought")).toBeTruthy();
    expect(screen.queryByTestId("python-code")).toBeNull();
  });
});

describe("ItemTimestamp", () => {
  it("invalid iso → no timestamp span rendered (Number.isNaN(d.getTime()) guard)", () => {
    const { container } = render(
      <TimelineView
        items={[
          makeItem({
            kind: "assistant_message",
            payload: "hello",
            created_at: "this is not a date",
          }),
        ]}
      />,
    );
    expect(container.querySelector("time")).toBeNull();
  });
});
