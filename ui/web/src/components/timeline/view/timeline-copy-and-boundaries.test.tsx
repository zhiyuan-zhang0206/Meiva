import { fireEvent, screen, waitFor } from "@testing-library/react";
import type { BackendTimelineItem } from "@/lib/contracts/types";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ChatMarkdownMock, ScrollAreaMock, cleanupTimelineTest, makeItem, render, revealCollapsedCards } from "./timeline-test-mock";
vi.mock("@/components/content/markdown", () => ({ ChatMarkdown: ChatMarkdownMock }));
vi.mock("@/components/ui/scroll-area", () => ({ ScrollArea: ScrollAreaMock }));
import { TimelineView } from "..";
afterEach(cleanupTimelineTest);

// meiva:note
// Copy is a PER-KIND whitelist (card.tsx CardConfig.copy): a block offers it only
// when its payload is a message the reader can quote — the human's message and
// the agent's own reply. Thinking, tool calls, tool output, the system prompt,
// attachments and system notes are the agent's machinery, not its conversation,
// and carry no copy control anywhere in the block: neither the hover band
// (timeline/buttons.tsx) nor a body-level one (PythonCode / EnvelopeContent).
// A whitelist, not "everything except …", so a kind added later must opt in
// instead of inheriting a button.
// meiva:link ui/web/src/docs/frontend-components/timeline-view/card-chrome.md
describe("Copy is scoped to message text (per-kind whitelist)", () => {
  const cases: {
    label: string;
    item: BackendTimelineItem;
    copy: boolean;
  }[] = [
    {
      label: "human inbound_chat (human text)",
      item: makeItem({ kind: "user_message", source: "user", payload: "hi" }),
      copy: true,
    },
    {
      label: "agent_chat (agent text)",
      item: makeItem({ kind: "assistant_message", payload: "done" }),
      copy: true,
    },
    {
      label: "inbound_chat from a peer agent (agent text)",
      item: makeItem({ kind: "system_note", note_type: "peer_message", source: "agent:42", payload: "peer says hi" }),
      copy: true,
    },
    {
      label: "inbound_chat from the system (no author to quote)",
      item: makeItem({ kind: "system_note", note_type: "platform_notice", source: "scheduler", payload: "wake-up" }),
      copy: false,
    },
    {
      label: "agent_code (tool call)",
      item: makeItem({ kind: "tool_call", payload: "print(1)" }),
      copy: false,
    },
  ];

  for (const { label, item, copy } of cases) {
    it(`${label}: ${copy ? "offers" : "offers no"} copy control`, () => {
      render(<TimelineView items={[item]} />);
      revealCollapsedCards();
      const copies = screen.queryAllByRole("button", { name: /copy/i });
      expect(copies).toHaveLength(copy ? 1 : 0);
      if (copy) expect(screen.getByLabelText("Copy message")).toBeTruthy();
    });
  }
});

// meiva:note
// The hover band itself (position, reveal, focus, touch) is unchanged by the
// whitelist; these assertions pin that it still exists wherever a kind does
// offer Copy.
// meiva:link ui/web/src/docs/frontend-components/timeline-view/card-chrome.md
describe("block-level copy actions (hover band)", () => {
  it("reveals the footer when the block is touched, and only then", () => {
    // meiva:note
    // A phone has no hover, so touching the block brings the time and Copy up for
    // a few seconds; leaving the band painted put chrome under every message for
    // good.
    // meiva:link ui/web/src/docs/frontend-components/timeline-view/card-chrome.md
    render(<TimelineView items={[makeItem({ kind: "assistant_message", payload: "ok" })]} />);
    const band = screen.getByLabelText("Copy message").parentElement;
    const row = screen.getByLabelText("Copy message").closest(".timeline-item");
    expect(row).not.toBeNull();
    expect(band?.className).toContain("opacity-0");
    fireEvent.pointerDown(row as HTMLElement, { pointerType: "touch" });
    expect(band?.className).toContain("opacity-100");
    expect(band?.className).toContain("pointer-events-auto");
    fireEvent.pointerDown(row as HTMLElement, { pointerType: "mouse" });
    expect(band?.className).toContain("opacity-100");
  });
});

describe("splitEnvelope boundary", () => {
  it.each([
    "First paragraph", "x".repeat(200), "[ordinary bracketed paragraph]",
    "[2026-11-14 Sat 16:05:51]", "User:",
  ])("preserves raw first paragraph in DOM and Copy: %s", async (first) => {
    const payload = `${first}\n\nSecond paragraph`;
    const { browser } = render(<TimelineView items={[makeItem({ kind: "user_message", source: "user", payload })]} />);
    expect(screen.getByTestId("user-message-bubble").textContent).toBe(payload);
    fireEvent.click(screen.getByLabelText("Copy message"));
    await waitFor(() => expect(browser.actions.copied).toEqual([payload]));
  });
});
