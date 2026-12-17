import { cleanup, fireEvent, screen } from "@testing-library/react";
import type { ReactElement } from "react";
import { afterEach, beforeEach, expect, it } from "vitest";

import type { QuestionItem } from "@/lib/contracts/types";
import { QUESTION_REGION_MAX_HEIGHT_CLASS } from "@/lib/layout/layout";
import { useStore } from "@/lib/state/store";
import { resetTransport, transport } from "@/test-support/fake-api";
import { renderWithProviders } from "@/test-support/render";
import { QuestionPanel } from "./pending-questions";

function PendingQuestions(props: { agentId: number; questions: QuestionItem[]; failed: boolean; maxWidthCss?: string }) {
  return <QuestionPanel {...props} answer={() => Promise.resolve({ kind: "settled" as const })} onSettled={() => undefined} onChanged={() => undefined} />;
}

const questions: QuestionItem[] = [1, 2].map((id) => ({
  id, agent_id: 7, agent_label: null, title: `Question ${id}`, content: null,
  created_at: new Date(2026, 10, 7, 13, id * 5).toISOString(), resolved_at: null,
  question: { type: "text", note_suggestion: `Suggested answer ${id}` },
}));

function renderQuestions(ui: ReactElement) {
  return renderWithProviders(ui, { wallNow: () => Date.parse("2026-11-07T00:00:00Z") });
}

beforeEach(() => {
  useStore.setState({ questionDrafts: {}, questionPanelCollapsed: {} });
  resetTransport();
  transport.getSettings.mockResolvedValue({ settings: [] });
});
afterEach(() => { cleanup(); });

it("opens expanded by default above the composer and retains independent drafts through collapse", () => {
  renderQuestions(<PendingQuestions agentId={7} questions={questions} failed={false} maxWidthCss="768px" />);
  const region = screen.getByTestId("pending-questions");
  expect(Array.from(region.classList)).toEqual(expect.arrayContaining(["relative", "h-[54px]"]));
  expect(region.getAttribute("data-question-panel")).toBe("open");
  expect(region.style.maxWidth).toBe("768px");
  const toggle = screen.getByRole("button", { name: "2 questions waiting" });
  expect(toggle.getAttribute("aria-expanded")).toBe("true");
  const answerLayer = document.getElementById(toggle.getAttribute("aria-controls")!)!;
  expect(Array.from(answerLayer.parentElement?.classList ?? [])).toEqual(expect.arrayContaining(["absolute", "bottom-2", "overflow-hidden", "rounded-xl"]));
  expect(Array.from(toggle.classList)).toEqual(expect.arrayContaining(["bottom-1.5", "left-1.5", "h-8", "rounded-md"]));
  const submit = screen.getByRole("button", { name: "Submit" });
  expect(Array.from(submit.classList)).toEqual(expect.arrayContaining(["h-8", "rounded-md", "px-3"]));
  expect(Array.from(submit.parentElement?.classList ?? [])).toEqual(expect.arrayContaining(["gap-1"]));
  const footer = submit.parentElement?.parentElement;
  expect(Array.from(footer?.classList ?? [])).toEqual(expect.arrayContaining(["min-h-11", "py-1.5", "pl-11", "pr-1.5"]));
  expect(answerLayer.parentElement).toBe(toggle.parentElement);
  const stamp = screen.getByText("11/7 13:05").closest("time");
  expect(stamp?.getAttribute("datetime")).toBe(questions[0].created_at);
  expect(stamp?.title).toBe("Asked 2026-11-07 13:05:00");
  const input = () => screen.getByRole<HTMLTextAreaElement>("textbox");
  expect(input().value).toBe("");
  fireEvent.change(input(), { target: { value: "First answer" } });
  fireEvent.click(screen.getByRole("button", { name: "Next question" }));
  expect(input().value).toBe("");
  expect(stamp?.textContent).toContain("11/7 13:10");
  expect(stamp?.getAttribute("datetime")).toBe(questions[1].created_at);
  fireEvent.change(input(), { target: { value: "Second answer" } });
  expect(screen.queryByText("2 questions waiting")).toBeNull();
  const viewport = input().closest('[data-slot="scroll-area-viewport"]')!;
  expect(viewport.className).toContain(QUESTION_REGION_MAX_HEIGHT_CLASS);
  expect(viewport.contains(screen.getByRole("button", { name: "Submit" }))).toBe(false);
  fireEvent.click(toggle);
  expect(toggle.getAttribute("aria-expanded")).toBe("false");
  expect(region.getAttribute("data-question-panel")).toBe("closed");
  expect(Array.from(footer?.classList ?? [])).toEqual(expect.arrayContaining(["min-h-11", "py-1.5", "pl-11", "pr-4"]));
  expect(screen.queryByRole("textbox")).toBeNull();
  expect(screen.getByText("2 questions waiting")).toBeTruthy();
  expect(screen.getByText("11/7 13:10").closest("time")).toBe(stamp);
  expect(screen.queryByRole("button", { name: "Submit" })).toBeNull();
  fireEvent.click(toggle);
  expect(toggle.getAttribute("aria-expanded")).toBe("true");
  expect(screen.queryByText("2 questions waiting")).toBeNull();
  expect(input().value).toBe("Second answer");
  fireEvent.click(screen.getByRole("button", { name: "Previous question" }));
  expect(input().value).toBe("First answer");
  expect(screen.getAllByRole("textbox")).toHaveLength(1);
});

it("shows a failed queue without losing its stale questions, and renders nothing for a known empty queue", () => {
  const { rerender } = renderQuestions(<PendingQuestions agentId={7} questions={questions} failed />);
  expect(screen.getByRole("status").textContent).toBe("Could not load pending questions.");
  expect(screen.getByRole("button", { name: "2 questions waiting" })).toBeTruthy();
  rerender(<PendingQuestions agentId={7} questions={[]} failed={false} />);
  expect(screen.queryByTestId("pending-questions")).toBeNull();
});

it("restores each agent's disclosure state when its question panel remounts", () => {
  const panel = (agentId: number, open = questions) => (
    <PendingQuestions key={agentId} agentId={agentId} questions={open} failed={false} />
  );
  const otherQuestions = [{ ...questions[0], id: 3, agent_id: 8 }];
  const { rerender } = renderQuestions(panel(7));
  const toggle = (label: string) => screen.getByRole("button", { name: label });
  fireEvent.click(toggle("2 questions waiting"));

  rerender(panel(8, otherQuestions));
  expect(toggle("1 question waiting").getAttribute("aria-expanded")).toBe("true");

  rerender(panel(7, []));
  expect(screen.queryByTestId("pending-questions")).toBeNull();
  rerender(panel(7));
  expect(toggle("2 questions waiting").getAttribute("aria-expanded")).toBe("false");
  fireEvent.click(toggle("2 questions waiting"));

  rerender(panel(8, otherQuestions));
  fireEvent.click(toggle("1 question waiting"));
  rerender(panel(7));
  expect(toggle("2 questions waiting").getAttribute("aria-expanded")).toBe("true");
  rerender(panel(8, otherQuestions));
  expect(toggle("1 question waiting").getAttribute("aria-expanded")).toBe("false");
});
