import { fireEvent, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it } from "vitest";

import { preloadChatMarkdown } from "@/components/content/markdown";
import type { BackendTimelineItem } from "@/lib/contracts/types";

import cases from "../../../../../../base/api_contracts/tests/fixtures/question_answer_cases.json";
import { cleanupTimelineTest, makeItem, render } from "../view/timeline-test-mock";
import { TimelineView } from "..";

beforeEach(preloadChatMarkdown);
afterEach(cleanupTimelineTest);

function answer(payload: string, fields: Partial<BackendTimelineItem> = {}): BackendTimelineItem {
  return makeItem({
    item_id: "inbox:9", kind: "system_note", note_type: "question_answer", source: "reply", inbound_id: 9, payload, ...fields,
  });
}

function show(name: string): HTMLElement {
  const found = cases.find((entry) => entry.name === name);
  if (!found) throw new Error(`No shared case named ${name}`);
  render(<TimelineView items={[answer(found.payload)]} />);
  return screen.getByTestId("user-message-bubble");
}

describe("the user's answers in the conversation", () => {
  it("shows the chosen label and the note, and the options on request", () => {
    const card = show("single choice with a comment");
    expect(within(card).getByText("When should this deploy?")).toBeTruthy();
    expect(within(card).getByText("Wait for the review")).toBeTruthy();
    expect(within(card).getByText("Review ends at noon.")).toBeTruthy();
    expect(within(card).getByText("Then ship.")).toBeTruthy();
    expect(card.textContent).not.toMatch(/Deploy now|Safer|Re: question|Selected/);

    const toggle = within(card).getByRole("button", { name: "Options (3)" });
    expect(toggle.getAttribute("aria-expanded")).toBe("false");
    fireEvent.click(toggle);
    const options = within(card).getAllByRole("listitem");
    expect(options.map((option) => within(option).queryByRole("img", { name: "Selected" }) !== null))
      .toEqual([false, true, false]);
    expect(options[0].textContent).toContain("Deploy now");
    expect(options[1].textContent).toContain("Safer");
    expect(options[2].textContent).toContain("the build is dropped");

    fireEvent.click(toggle);
    expect(within(card).queryAllByRole("listitem")).toHaveLength(0);
  });

  it("shows every chosen label of a multiple choice", () => {
    const card = show("multiple choices");
    expect(within(card).getByText("Web")).toBeTruthy();
    expect(within(card).getByText("CLI")).toBeTruthy();
    expect(within(card).queryByText("Desktop")).toBeNull();
  });

  it("shows a comment alone without a word about the selection", () => {
    const card = show("a comment alone");
    expect(card.textContent).toContain("Neither.");
    expect(card.textContent).not.toMatch(/none/i);
  });

  it("shows a text answer whole, with nothing to open", () => {
    const card = show("text");
    expect(card.textContent).toContain("Harbor");
    expect(card.textContent).toContain("or Haven");
    expect(within(card).queryByRole("button")).toBeNull();
  });

  it("says that a question was skipped", () => {
    expect(within(show("skipped")).getByText("Skipped")).toBeTruthy();
  });

  it("keeps the questions of one submission in one card, each with its own options", () => {
    const card = show("one submission of several questions");
    expect(screen.getAllByTestId("user-message-bubble")).toHaveLength(1);
    expect(within(card).getByText("Cancel it")).toBeTruthy();
    expect(within(card).getByText("The rest follows.")).toBeTruthy();
    expect(within(card).getByText("Harbor")).toBeTruthy();
    expect(within(card).getByText("Skipped")).toBeTruthy();
    const toggles = within(card).getAllByRole("button", { name: "Options (3)" });
    expect(toggles).toHaveLength(2);
    fireEvent.click(toggles[1]);
    expect(toggles.map((toggle) => toggle.getAttribute("aria-expanded"))).toEqual(["false", "true"]);
  });

  it("offers nothing to open when the card already says it all", () => {
    render(<TimelineView items={[answer('Re: question #1 "Ship it?"\n\nOptions:\n1. Yes\n\nSelected: 1')]} />);
    expect(within(screen.getByTestId("user-message-bubble")).queryByRole("button")).toBeNull();
  });

  it("shows a text it cannot read whole, as Markdown", () => {
    render(<TimelineView items={[answer("An **older** reply\n\nSelected: both")]} />);
    const card = screen.getByTestId("user-message-bubble");
    expect(card.textContent).toContain("Selected: both");
    expect(within(card).getByText("older").tagName).toBe("STRONG");
    expect(screen.queryByTestId("question-answer")).toBeNull();
  });
});

describe("an answer divides the work like a message", () => {
  const start = makeItem({ item_id: "inbox:1", kind: "user_message", source: "user", payload: "Start" });
  const before = makeItem({ item_id: "before", kind: "reasoning", payload: "First step" });
  const after = makeItem({ item_id: "after", kind: "reasoning", payload: "Second step" });
  const read = answer('Re: question #1 "Ship it?"\n\nAnswer: yes');
  const order = (container: HTMLElement) =>
    [...container.querySelectorAll('[data-testid="turn-toggle"], [data-testid="question-answer"]')]
      .map((node) => node.getAttribute("data-testid"));

  it("stands below the running work while it waits, then where the turn read it", () => {
    const { container, rerender } = render(
      <TimelineView items={[start, before, { ...read, status: "pending", waiting_input: true }]} turnActive />,
    );
    expect(order(container)).toEqual(["turn-toggle", "question-answer"]);

    rerender(<TimelineView items={[start, before, read, after]} turnActive />);
    expect(order(container)).toEqual(["turn-toggle", "question-answer", "turn-toggle"]);
    expect(screen.getAllByTestId("turn-toggle").map((toggle) => toggle.textContent.split(" ")[0]))
      .toEqual(["Worked", "Working"]);

    rerender(<TimelineView items={[start, before, read, after]} turnActive={false} />);
    expect(order(container)).toEqual(["turn-toggle", "question-answer", "turn-toggle"]);
  });
});
