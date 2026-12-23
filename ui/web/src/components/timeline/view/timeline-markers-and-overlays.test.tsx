import { screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ChatMarkdownMock, ScrollAreaMock, cleanupTimelineTest, makeItem, render, revealCollapsedCards } from "./timeline-test-mock";
vi.mock("@/components/content/markdown", () => ({ ChatMarkdown: ChatMarkdownMock }));
vi.mock("@/components/ui/scroll-area", () => ({ ScrollArea: ScrollAreaMock }));
import { TimelineView } from "..";
afterEach(cleanupTimelineTest);
describe("ItemView: system_marker → LifecycleChip", () => {
  it("source='lifecycle_interrupt' → Interrupted chip naming who interrupted", () => {
    render(<TimelineView items={[makeItem({ kind: "system_note", source: "lifecycle_interrupt", payload: "[ts] Your running turn was interrupted by agent:7. Their message follows." })]} />);
    revealCollapsedCards();
    expect(screen.getByText("Interrupted")).toBeTruthy();
    expect(screen.getByText(/interrupted by agent:7/)).toBeTruthy();
  });
});

describe("ItemView: system_marker → ephemeral by payload", () => {
  it("payload='status:Cancellation requested.' → silent, not rendered and does not split TurnBlocks", () => {
    render(
      <TimelineView
        items={[
          makeItem({ item_id: "1.0", kind: "reasoning", payload: "step 1", started_at: "2026-05-15T12:00:00.000Z", ended_at: "2026-05-15T12:00:00.500Z" }),
          makeItem({ item_id: "2.0", kind: "system_note", payload: "status:Cancellation requested." }),
          makeItem({ item_id: "3.0", kind: "reasoning", payload: "step 2", started_at: "2026-05-15T12:00:00.500Z", ended_at: "2026-05-15T12:00:01.000Z" }),
        ]}
      />,
    );
    expect(screen.queryByText(/Cancellation requested/)).toBeNull();
    expect(screen.getAllByText(/^Worked for 1s$/)).toHaveLength(1);
  });
});

describe("CopyButton", () => {
  it("partial agent_chat does not show CopyButton (only final is copyable)", () => {
    render(
      <TimelineView
        items={[
          makeItem({ kind: "assistant_message", payload: "streaming...", partial: true }),
        ]}
      />,
    );
    expect(screen.queryByLabelText("Copy message")).toBeNull();
  });
});

describe("Scroll-to-bottom button + multi-item render order", () => {
  it("multi-item renders in items order (DOM order = items order)", () => {
    render(
      <TimelineView
        items={[
          makeItem({ item_id: "1", kind: "assistant_message", payload: "first" }),
          makeItem({ item_id: "2", kind: "assistant_message", payload: "second" }),
          makeItem({ item_id: "3", kind: "assistant_message", payload: "third" }),
        ]}
      />,
    );
    const markdowns = screen.getAllByTestId("chat-markdown");
    expect(markdowns.map((m) => m.textContent)).toEqual(["first", "second", "third"]);
  });
});

// meiva:note
// One motion contract for the one ring: it turns while a load is in flight, and a
// reader who asked for reduced motion gets the same ring breathing (opacity
// only) rather than a frozen frame. `motion-reduce:animate-none` is the
// regression this pins — a still ring reads as stuck, not busy ("it doesn't spin any more, it's a
// static animation").
// meiva:link ui/web/src/docs/frontend-components/timeline-view/sticky-scroll.md
describe("loading ring motion (cold load, pull strip, scroll-to-bottom)", () => {
  const expectRingMoves = (ring: Element | null) => {
    expect(ring).not.toBeNull();
    const classes = ring?.getAttribute("class") ?? "";
    expect(classes).toContain("animate-spin");
    expect(classes).toContain("motion-reduce:animate-pulse");
    expect(classes).not.toContain("motion-reduce:animate-none");
    expect((ring as SVGElement).style.transform).toBe("");
  };

  it("cold load: the ring turns", () => {
    render(<TimelineView items={[]} loading />);
    expectRingMoves(screen.getByTestId("cold-load-ring"));
  });

});
