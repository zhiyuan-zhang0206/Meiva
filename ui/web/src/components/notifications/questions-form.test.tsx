// meiva:note
// The question batch: one form for all of an agent's open questions, each answered or skipped, one
// submission, and a changed open set merges without losing what the user already filled in.

import { cleanup, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { useRef } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  QuestionBatchActions,
  QuestionBatchBody,
  useQuestionBatch,
  type QuestionBatchAnswer,
} from "./questions-form";
import { pressEnter } from "@/test-support/enter-key";
import type { AnswerQuestions, PendingQuestion } from "@/lib/contracts/types";
import { useStore } from "@/lib/state/store";
import { renderWithProviders } from "@/test-support/render";

function q(id: number, overrides: Partial<PendingQuestion> = {}): PendingQuestion {
  return {
    id, title: `Question ${id}`, content: null,
    created_at: "2026-11-07T00:00:00Z", question: { type: "text" },
    ...overrides,
  };
}

const choice = (type: "single_select" | "multi_select") => ({
  type, options: [{ id: "web", label: "Web" }, { id: "cli", label: "CLI" }],
}) as PendingQuestion["question"];

// meiva:note
// The agent's answer call, recorded with the agent it was for so a test can tell two agents apart.
const answerCall = vi.fn<(agentId: number, body: AnswerQuestions, key: string) => ReturnType<QuestionBatchAnswer<PendingQuestion>>>();

function QuestionsForm({ agentId, questions, onSettled, onChanged }: {
  agentId: number;
  questions: readonly PendingQuestion[];
  onSettled: (ids: number[]) => void | Promise<void>;
  onChanged: (open: PendingQuestion[]) => void;
}) {
  const rootRef = useRef<HTMLDivElement>(null);
  const batch = useQuestionBatch({
    agentId,
    questions,
    answer: (body, key) => answerCall(agentId, body, key),
    answerable: true,
    onSettled,
    onChanged,
    rootRef,
  });
  if (!batch.question) return null;
  return (
    <div ref={rootRef}>
      <QuestionBatchBody batch={batch} />
      <QuestionBatchActions batch={batch} />
    </div>
  );
}

function renderForm(questions: PendingQuestion[], handlers: { onSettled?: (ids: number[]) => void; onChanged?: (open: PendingQuestion[]) => void } = {}) {
  return renderWithProviders(
    <QuestionsForm agentId={7} questions={questions} onSettled={handlers.onSettled ?? vi.fn()} onChanged={handlers.onChanged ?? vi.fn()} />,
  );
}

const next = () => fireEvent.click(screen.getByRole("button", { name: "Next question" }));
const previous = () => fireEvent.click(screen.getByRole("button", { name: "Previous question" }));
const submit = () => screen.getByRole<HTMLButtonElement>("button", { name: "Submit" });
const article = (n: number) => within(screen.getByRole("article", { name: `Question ${n}` }));

beforeEach(() => {
  useStore.setState({ questionDrafts: {} });
  answerCall.mockReset();
});
afterEach(cleanup);

describe("question batch", () => {
  it("shows one question at a time in id order and keeps drafts while navigating", () => {
    renderForm([q(5), q(3)]);
    expect(screen.getAllByRole("article")).toHaveLength(1);
    expect(screen.getByRole<HTMLButtonElement>("button", { name: "Previous question" }).disabled).toBe(true);
    expect(screen.getByText("1 / 2")).toBeTruthy();
    expect(submit().disabled).toBe(true);
    fireEvent.change(article(3).getByRole("textbox"), { target: { value: "x" } });
    expect(submit().disabled).toBe(true);
    next();
    expect(screen.queryByRole("article", { name: "Question 3" })).toBeNull();
    expect(screen.getByRole<HTMLButtonElement>("button", { name: "Next question" }).disabled).toBe(true);
    expect(screen.getByText("2 / 2")).toBeTruthy();
    expect(screen.queryByRole("button", { name: /skip/i })).toBeNull();
    expect(submit().disabled).toBe(false);
    previous();
    expect(article(3).getByRole<HTMLTextAreaElement>("textbox").value).toBe("x");
    expect(submit().disabled).toBe(true);
    next();
    expect(submit().disabled).toBe(false);
    expect(answerCall).not.toHaveBeenCalled();
  });

  it("sends one submission with a choice, a comment-only answer, a text answer and a skip", async () => {
    answerCall.mockResolvedValue({ kind: "settled" });
    const onSettled = vi.fn();
    renderForm([q(1, { question: choice("single_select") }), q(2, { question: choice("multi_select") }), q(3), q(4)], { onSettled });
    fireEvent.click(article(1).getByRole("radio", { name: /Web/ }));
    next();
    fireEvent.change(article(2).getByRole("textbox"), { target: { value: "none of these" } });
    next();
    fireEvent.change(article(3).getByRole("textbox"), { target: { value: "because" } });
    next();
    fireEvent.change(article(4).getByRole("textbox"), { target: { value: " \n " } });
    fireEvent.click(submit());
    await waitFor(() => expect(onSettled).toHaveBeenCalledWith([1, 2, 3, 4]));
    expect(answerCall).toHaveBeenCalledTimes(1);
    expect(answerCall.mock.calls[0][0]).toBe(7);
    expect(answerCall.mock.calls[0][1]).toEqual({
      expected_ids: [1, 2, 3, 4],
      results: [
        { id: 1, answer: { option_ids: ["web"] } },
        { id: 2, answer: { option_ids: [], comment: "none of these" } },
        { id: 3, answer: { text: "because" } },
        { id: 4 },
      ],
    });
  });

  it("is usable again after a successful submission while the form stays mounted (a new question arrived)", async () => {
    answerCall.mockResolvedValue({ kind: "settled" });
    const onSettled = vi.fn();
    const { rerender } = renderForm([q(1)], { onSettled });
    fireEvent.change(article(1).getByRole("textbox"), { target: { value: "x" } });
    fireEvent.click(submit());
    await waitFor(() => expect(onSettled).toHaveBeenCalledWith([1]));
    rerender(<QuestionsForm agentId={7} questions={[q(2)]} onSettled={onSettled} onChanged={vi.fn()} />);
    expect(article(2).getByRole<HTMLTextAreaElement>("textbox").disabled).toBe(false);
    fireEvent.change(article(2).getByRole("textbox"), { target: { value: "y" } });
    expect(submit().disabled).toBe(false);
  });

  it("submits an all-blank batch only from the last question", async () => {
    answerCall.mockResolvedValue({ kind: "settled" });
    renderForm([q(1, { question: choice("single_select") }), q(2)]);
    fireEvent.click(submit());
    expect(answerCall).not.toHaveBeenCalled();
    next();
    fireEvent.click(submit());
    await waitFor(() => expect(answerCall).toHaveBeenCalledWith(7, {
      expected_ids: [1, 2], results: [{ id: 1 }, { id: 2 }],
    }, expect.any(String)));
  });

  it("submits the completed batch with Enter and preserves Shift+Enter editing", async () => {
    answerCall.mockResolvedValue({ kind: "settled" });
    renderForm([q(1), q(2)]);
    fireEvent.change(article(1).getByRole("textbox"), { target: { value: "one" } });
    next();
    const answer = article(2).getByRole<HTMLTextAreaElement>("textbox");
    fireEvent.change(answer, { target: { value: "two" } });
    answer.setSelectionRange(3, 3);
    pressEnter(answer, { shiftKey: true });
    expect(answer.value).toBe("two\n");
    expect(answerCall).not.toHaveBeenCalled();
    pressEnter(answer);
    await waitFor(() => expect(answerCall).toHaveBeenCalledTimes(1));
  });

  it.each(["single_select", "multi_select"] as const)("submits a %s Note with Enter", async (type) => {
    answerCall.mockResolvedValue({ kind: "settled" });
    renderForm([q(1, { question: choice(type) })]);
    const note = article(1).getByRole<HTMLTextAreaElement>("textbox");
    fireEvent.change(note, { target: { value: "my note" } });
    pressEnter(note);
    await waitFor(() => expect(answerCall).toHaveBeenCalledWith(7, {
      expected_ids: [1], results: [{ id: 1, answer: { option_ids: [], comment: "my note" } }],
    }, expect.any(String)));
  });

  it("leaves IME confirmation and Shift+Enter to the editor and suppresses held Enter", () => {
    renderForm([q(1)]);
    const answer = article(1).getByRole<HTMLTextAreaElement>("textbox");
    for (const init of [{ isComposing: true }, { keyCode: 229 }, { shiftKey: true }]) {
      expect(fireEvent.keyDown(answer, { key: "Enter", ...init })).toBe(true);
    }
    expect(fireEvent.keyDown(answer, { key: "Process" })).toBe(true);
    expect(fireEvent.keyDown(answer, { key: "Enter", repeat: true })).toBe(false);
    expect(answerCall).not.toHaveBeenCalled();
  });

  // meiva:note
  // Enter goes on: from an earlier question to the next one with the caret in its answer, and only
  // the last question's Enter submits.
  // meiva:link ui/web/src/docs/frontend-state/shared-context/questions.md
  it("moves from an earlier question to the next one with Enter, and submits only from the last", async () => {
    answerCall.mockResolvedValue({ kind: "settled" });
    renderForm([q(1), q(2, { question: choice("single_select") }), q(3)]);
    const first = article(1).getByRole<HTMLTextAreaElement>("textbox");
    fireEvent.change(first, { target: { value: "one" } });
    pressEnter(first);
    expect(first.value).toBe("one");
    expect(screen.getByText("2 / 3")).toBeTruthy();
    expect(document.activeElement).toBe(article(2).getByRole("textbox"));
    expect(answerCall).not.toHaveBeenCalled();

    pressEnter(article(2).getByRole("textbox"));
    expect(screen.getByText("3 / 3")).toBeTruthy();
    const last = article(3).getByRole<HTMLTextAreaElement>("textbox");
    expect(document.activeElement).toBe(last);
    expect(answerCall).not.toHaveBeenCalled();

    fireEvent.change(last, { target: { value: "three" } });
    pressEnter(last);
    await waitFor(() => expect(answerCall).toHaveBeenCalledWith(7, {
      expected_ids: [1, 2, 3],
      results: [{ id: 1, answer: { text: "one" } }, { id: 2 }, { id: 3, answer: { text: "three" } }],
    }, expect.any(String)));
  });

  it.each(["text", "single_select"] as const)("accepts %s suggestions only with Tab or Right Arrow", async (type) => {
    answerCall.mockResolvedValue({ kind: "settled" });
    const question = type === "text" ? { type } as const : choice(type);
    renderForm([q(1, { question: { ...question, note_suggestion: "suggested" } })]);
    const answer = article(1).getByRole<HTMLTextAreaElement>("textbox");
    expect(answer.value).toBe("");
    fireEvent.keyDown(answer, { key: "Tab", shiftKey: true });
    expect(answer.value).toBe("");
    fireEvent.keyDown(answer, { key: "Tab" });
    expect(answer.value).toBe("suggested");
    expect(answerCall).not.toHaveBeenCalled();
    fireEvent.change(answer, { target: { value: "" } });
    fireEvent.keyDown(answer, { key: "ArrowRight" });
    expect(answer.value).toBe("suggested");
    fireEvent.change(answer, { target: { value: "" } });
    pressEnter(answer);
    await waitFor(() => expect(answerCall).toHaveBeenCalledWith(7, {
      expected_ids: [1], results: [{ id: 1 }],
    }, expect.any(String)));
  });

  it("disables the controls only while a submission is in flight", async () => {
    answerCall.mockImplementation(() => new Promise<never>(() => undefined));
    renderForm([q(1)]);
    fireEvent.change(article(1).getByRole("textbox"), { target: { value: "x" } });
    const answer = article(1).getByRole<HTMLTextAreaElement>("textbox");
    pressEnter(answer);
    fireEvent.keyDown(answer, { key: "Enter" });
    await waitFor(() => expect(answer.disabled).toBe(true));
    fireEvent.click(submit());
    expect(answerCall).toHaveBeenCalledTimes(1);
  });

  it("reports a failure, keeps every draft and retries the same intent under the same key", async () => {
    answerCall.mockRejectedValueOnce(new TypeError("response lost")).mockResolvedValue({ kind: "settled" });
    renderForm([q(1)]);
    fireEvent.change(article(1).getByRole("textbox"), { target: { value: "x" } });
    pressEnter(article(1).getByRole<HTMLTextAreaElement>("textbox"));
    expect((await screen.findByRole("alert")).textContent).toContain("Submit failed");
    expect(article(1).getByRole<HTMLTextAreaElement>("textbox").value).toBe("x");
    pressEnter(article(1).getByRole<HTMLTextAreaElement>("textbox"));
    await waitFor(() => expect(answerCall).toHaveBeenCalledTimes(2));
    expect(answerCall.mock.calls[1]).toEqual(answerCall.mock.calls[0]);
  });

  it("takes the latest open set when the server's differs, states it as a fact, and keeps the drafts of the questions still open", async () => {
    const latest = [q(1), q(3)];
    answerCall.mockResolvedValue({ kind: "changed", open: latest });
    const onChanged = vi.fn();
    const { rerender } = renderForm([q(1), q(2)], { onChanged });
    fireEvent.change(article(1).getByRole("textbox"), { target: { value: "kept" } });
    next();
    fireEvent.click(submit());
    await waitFor(() => expect(onChanged).toHaveBeenCalledWith(latest));
    expect(screen.getByRole("status").textContent).toBe("The questions changed. Review them and submit again.");
    rerender(<QuestionsForm agentId={7} questions={latest} onSettled={vi.fn()} onChanged={onChanged} />);
    expect(article(1).getByRole<HTMLTextAreaElement>("textbox").value).toBe("kept");
    expect(submit().disabled).toBe(true);
    next();
    expect(article(3).getByRole<HTMLTextAreaElement>("textbox").value).toBe("");
    expect(submit().disabled).toBe(false);
  });

  it("keeps drafts when the user goes to another agent and comes back", () => {
    const first = renderForm([q(1), q(2)]);
    fireEvent.change(article(1).getByRole("textbox"), { target: { value: "kept" } });
    next();
    first.unmount();
    renderForm([q(1), q(2)]);
    expect(article(1).getByRole<HTMLTextAreaElement>("textbox").value).toBe("kept");
    next();
    expect(article(2).getByRole<HTMLTextAreaElement>("textbox").value).toBe("");
    expect(submit().disabled).toBe(false);
  });

  it("does not show one agent's drafts to another", () => {
    const first = renderForm([q(1)]);
    fireEvent.change(article(1).getByRole("textbox"), { target: { value: "mine" } });
    first.unmount();
    renderWithProviders(
      <QuestionsForm agentId={9} questions={[q(1)]} onSettled={vi.fn()} onChanged={vi.fn()} />,
    );
    expect(article(1).getByRole<HTMLTextAreaElement>("textbox").value).toBe("");
  });

  it("drops the drafts of questions that are no longer open and of the ones just answered", async () => {
    answerCall.mockResolvedValue({ kind: "settled" });
    const { rerender } = renderForm([q(1), q(2)]);
    fireEvent.change(article(1).getByRole("textbox"), { target: { value: "a" } });
    next();
    fireEvent.change(article(2).getByRole("textbox"), { target: { value: "b" } });
    expect(Object.keys(useStore.getState().questionDrafts[7] ?? {})).toEqual(["1", "2"]);
    rerender(<QuestionsForm agentId={7} questions={[q(2)]} onSettled={vi.fn()} onChanged={vi.fn()} />);
    await waitFor(() => expect(Object.keys(useStore.getState().questionDrafts[7] ?? {})).toEqual(["2"]));
    fireEvent.click(submit());
    await waitFor(() => expect(useStore.getState().questionDrafts[7]).toBeUndefined());
  });
});
