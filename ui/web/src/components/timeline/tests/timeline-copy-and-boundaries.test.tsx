import { fireEvent, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { cleanupTimelineTest, makeItem, renderTimeline as render, revealCollapsedCards } from "../view/timeline-test-mock";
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
  it.each([
    [
      "human inbound_chat (human text): offers copy control",
      { kind: "user_message", source: "user", payload: "hi" },
      true,
    ],
    [
      "agent_chat (agent text): offers copy control",
      { kind: "assistant_message", payload: "done" },
      true,
    ],
    [
      "inbound_chat from a peer agent (agent text): offers copy control",
      { kind: "system_note", note_type: "peer_message", source: "agent:42", payload: "peer says hi" },
      true,
    ],
    [
      "the user's answer to a question: offers copy control",
      { kind: "system_note", note_type: "question_answer", source: "reply", payload: 'Re: question #1 "Ship it?"\n\nAnswer: yes' },
      true,
    ],
    [
      "inbound_chat from the system (no author to quote): offers no copy control",
      { kind: "system_note", note_type: "platform_notice", source: "scheduler", payload: "wake-up" },
      false,
    ],
    [
      "agent_code (tool call): offers no copy control",
      { kind: "tool_call", payload: "print(1)" },
      false,
    ],
  ] as const)("%s", (_name, fields, copy) => {
    render(<TimelineView items={[makeItem(fields)]} />);
    revealCollapsedCards();
    const copies = screen.queryAllByRole("button", { name: /copy/i });
    expect(copies).toHaveLength(copy ? 1 : 0);
    if (copy) expect(screen.getByLabelText("Copy message")).toBeTruthy();
  });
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
  async function expectRawFirstParagraph(first: string) {
    const payload = `${first}\n\nSecond paragraph`;
    const { browser } = render(<TimelineView items={[makeItem({ kind: "user_message", source: "user", payload })]} />);
    expect(screen.getByTestId("user-message-bubble").textContent).toBe(payload);
    fireEvent.click(screen.getByLabelText("Copy message"));
    await waitFor(() => expect(browser.actions.copied).toEqual([payload]));
  }

  it.each([
    "First paragraph", "[ordinary bracketed paragraph]",
    "[2026-11-14 Sat 16:05:51]", "User:",
  ])("preserves raw first paragraph in DOM and Copy: %s", expectRawFirstParagraph);

  it("preserves a 200-character first paragraph in DOM and Copy", () =>
    expectRawFirstParagraph("x".repeat(200)));
});
