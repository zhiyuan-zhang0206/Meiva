import { fireEvent, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ChatMarkdownMock, ScrollAreaMock, cleanupTimelineTest, makeItem, render, revealCollapsedCards } from "./timeline-test-mock";
vi.mock("@/components/content/markdown", () => ({ ChatMarkdown: ChatMarkdownMock }));
vi.mock("@/components/ui/scroll-area", () => ({ ScrollArea: ScrollAreaMock }));
import { TimelineView } from "..";
afterEach(cleanupTimelineTest);

describe("ItemView: agent_code + agent_reasoning", () => {
  it("agent_code renders PythonCode below a monochrome 'Tool call' toggle chip without a line count", () => {
    render(
      <TimelineView
        items={[makeItem({ kind: "tool_call", payload: "print(1)" })]}
      />,
    );
    revealCollapsedCards();
    expect(screen.getByTestId("python-code").textContent).toBe("print(1)");
    expect(screen.getByText("Tool call")).toBeTruthy();
    expect(screen.queryByText(/line of code/)).toBeNull();
  });
});

describe("ItemView: system_prompt", () => {
  const PROMPT = "You are Meiva.\nAct via execute_code.\nThird line.";
  it("clicking the turn toggle opens the prompt card collapsed without a line count; a second click expands it", () => {
    render(
      <TimelineView
        items={[makeItem({ kind: "system_note", note_type: "platform_notice", payload: PROMPT, created_at: null })]}
      />,
    );
    fireEvent.click(screen.getByTestId("turn-toggle"));
    expect(screen.getByText("Note")).toBeTruthy();
    expect(screen.queryByText(/lines/)).toBeNull();
    expect(screen.queryByText(/Act via execute_code/)).toBeNull();
    fireEvent.click(screen.getByTestId("card-toggle"));
    expect(screen.getByText(/Act via execute_code/)).toBeTruthy();
  });
});

describe("the reason a turn failed", () => {
  it("shows its text outside the folded work before it", () => {
    render(
      <TimelineView
        items={[
          makeItem({ item_id: "1.0", kind: "tool_call", payload: "print(1)" }),
          makeItem({
            item_id: "2.0", kind: "system_note", note_type: "platform_notice",
            source: "status:failed", payload: "The API key is not valid.",
          }),
        ]}
      />,
    );
    expect(screen.getByTestId("turn-toggle")).toBeTruthy();
    expect(screen.getByTestId("marker-error").textContent).toContain("The API key is not valid.");
  });
});

describe("ItemView: inbound_chat source-driven rendering", () => {
  it("source='user' → renders right-aligned user-message-bubble with no CardHeader", () => {
    const { container } = render(
      <TimelineView
        items={[
          makeItem({
            kind: "user_message",
            source: "user",
            payload: "from web",
          }),
        ]}
      />,
    );
    expect(screen.getByTestId("user-message-bubble").textContent).toBe("from web");
    expect(container.querySelector('[data-message-role="user"]')).not.toBeNull();
    expect(screen.queryByTestId("card-toggle")).toBeNull();
  });
});

describe("ItemView: code_output", () => {
  it("renders full payload inside a single pre block without splitting the first line or indenting the child body", () => {
    const payload = "Code execution output [2026-05-15]:\n\nstdout: hi";
    const { container } = render(
      <TimelineView
        items={[
          makeItem({
            kind: "tool_call_output",
            payload,
          }),
        ]}
      />,
    );
    revealCollapsedCards();
    const cardToggle = screen.getByTestId("card-toggle");
    expect(cardToggle.className).toContain("px-1");
    expect(cardToggle.className).not.toContain("sm:px-3");
    const pre = container.querySelector("pre");
    expect(pre?.textContent).toBe(payload);
    expect(pre?.parentElement?.className).toContain("px-1");
    expect(pre?.parentElement?.className).not.toContain("pl-5");
  });
});

describe("ItemView: monochrome secondary headers and turn child defaults", () => {

  it("keeps the latest internal assistant text folded and lets the user expand it", () => {
    render(
      <TimelineView
        items={[
          makeItem({
            item_id: "1.0",
            kind: "assistant_message",
            reply_mode: "prefix",
            payload: "Internal closing text",
          }),
        ]}
      />,
    );
    expect(screen.queryByText("Internal closing text")).toBeNull();
    fireEvent.click(screen.getByTestId("turn-toggle"));
    expect(screen.getByText("Internal closing text")).toBeTruthy();
  });
});
