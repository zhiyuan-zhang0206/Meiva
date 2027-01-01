"use client";

import { ChevronLeft, ChevronRight, LoaderCircle } from "lucide-react";
import { useEffect, useMemo, useRef, useState } from "react";

import { ConversationMarkdown } from "@/components/content/markdown";
import { ItemTimestamp } from "@/components/timeline/timestamp";
import { Button } from "@/components/ui/button";
import { ScrollArea } from "@/components/ui/scroll-area";
import { errMsg } from "@/lib/contracts/errors";
import type { AnswerQuestions, QuestionDisplay } from "@/lib/contracts/types";
import { cn } from "@/lib/format/utils";
import { FLEX, MIN_W_0, QUESTION_REGION_MAX_HEIGHT_CLASS } from "@/lib/layout/layout";
import { newOperationKey } from "@/lib/transport/operation-key";

import { EMPTY_DRAFT, type QuestionDraft } from "@/lib/state/question-drafts-plan";
import { useStore } from "@/lib/state/store";
import { questionBatchIntent, type QuestionSubmitFeedback } from "@/lib/transport/transport-context";

import { QuestionForm, answerFromDraft } from "./question-form";

// meiva:note
// Enter on a question that is not the last moves to the next one and puts the caret in its answer;
// Enter on the last one is Submit.
// Submit on the last page resolves the whole open set in question ID order.
// Empty drafts are sent as ID-only results. If the set changes, the server
// returns the latest questions and the caller keeps drafts that are still open.
// A retry of the same batch reuses its operation key.
// meiva:link meiva_builtins/features/fleet/docs/questions.md
export type QuestionBatchAnswer<T extends QuestionDisplay> = (
  body: AnswerQuestions, key: string,
) => Promise<{ kind: "settled" } | { kind: "changed"; open: T[] }>;

export interface QuestionBatchState<T extends QuestionDisplay> {
  readonly ordered: readonly T[];
  readonly index: number;
  readonly question: T | undefined;
  readonly nextQuestion: T | undefined;
  readonly draft: QuestionDraft;
  readonly pending: boolean;
  readonly answerable: boolean;
  readonly error: string | null;
  readonly changed: boolean;
  readonly feedback?: QuestionSubmitFeedback;
  readonly submit: () => Promise<void>;
  readonly enter: () => void;
  readonly selectQuestion: (id: number) => void;
  readonly setDraft: (draft: QuestionDraft) => void;
}

export function useQuestionBatch<T extends QuestionDisplay>({
  agentId, questions, answer, answerable = true, onSettled, onChanged, feedback, preservedDraftIds, rootRef,
}: {
  agentId: string | number;
  questions: readonly T[];
  answer: QuestionBatchAnswer<T>;
  answerable?: boolean;
  onSettled: (ids: number[]) => void | Promise<void>;
  onChanged: (open: T[]) => void;
  feedback?: QuestionSubmitFeedback;
  preservedDraftIds?: readonly number[];
  rootRef: React.RefObject<HTMLDivElement | null>;
}): QuestionBatchState<T> {
  const ordered = useMemo(() => [...questions].sort((a, b) => a.id - b.id), [questions]);
  const drafts = useStore((st) => st.questionDrafts[agentId]);
  const setQuestionDraft = useStore((st) => st.setQuestionDraft);
  const clearQuestionDrafts = useStore((st) => st.clearQuestionDrafts);
  const pruneQuestionDrafts = useStore((st) => st.pruneQuestionDrafts);
  const [selectedId, setSelectedId] = useState<number | null>(null);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [changed, setChanged] = useState(false);
  const inFlight = useRef(false);
  const attempt = useRef<{ intent: string; key: string } | null>(null);
  const draftOf = (id: number): QuestionDraft => drafts?.[id] ?? EMPTY_DRAFT;

  // meiva:note
  // A question that is no longer open leaves no draft behind, except IDs still in flight.
  const openIds = useMemo(() => ordered.map((q) => q.id), [ordered]);
  useEffect(() => {
    if (openIds.length === 0) return;
    const keepIds = preservedDraftIds && preservedDraftIds.length > 0
      ? [...openIds, ...preservedDraftIds]
      : openIds;
    pruneQuestionDrafts(agentId, keepIds);
  }, [agentId, openIds, preservedDraftIds, pruneQuestionDrafts]);

  const index = Math.max(0, ordered.findIndex((q) => q.id === selectedId));
  const question = ordered.at(index);
  const focusAnswer = useRef(false);
  const shownId = question?.id;
  useEffect(() => {
    if (!focusAnswer.current) return;
    focusAnswer.current = false;
    rootRef.current?.querySelector<HTMLTextAreaElement>("article textarea")?.focus();
  }, [rootRef, shownId]);

  const nextQuestion = ordered.at(index + 1);
  const draft = question ? draftOf(question.id) : EMPTY_DRAFT;

  const submit = async () => {
    if (!question || !answerable || nextQuestion || inFlight.current) return;
    const body: AnswerQuestions = {
      expected_ids: openIds,
      results: ordered.map((q) => {
        const answerValue = answerFromDraft(q.question, draftOf(q.id));
        return answerValue ? { id: q.id, answer: answerValue } : { id: q.id };
      }),
    };
    inFlight.current = true;
    setPending(true);
    setError(null);
    setChanged(false);
    try {
      const intent = questionBatchIntent(agentId, body);
      if (attempt.current?.intent !== intent) {
        attempt.current = feedback?.retry?.intent === intent
          ? feedback.retry
          : { intent, key: newOperationKey() };
      }
      const result = await answer(body, attempt.current.key);
      if (result.kind === "changed") {
        setChanged(true);
        setPending(false);
        onChanged(result.open);
        return;
      }
      clearQuestionDrafts(agentId, body.expected_ids);
      try {
        await onSettled(body.expected_ids);
      } finally {
        setPending(false);
      }
    } catch (e: unknown) {
      setError(`Submit failed: ${errMsg(e)}`);
      setPending(false);
    } finally {
      inFlight.current = false;
    }
  };

  const enter = () => {
    if (!nextQuestion) {
      void submit();
      return;
    }
    focusAnswer.current = true;
    setSelectedId(nextQuestion.id);
  };

  return {
    ordered,
    index,
    question,
    nextQuestion,
    draft,
    pending,
    answerable,
    error,
    changed,
    feedback,
    submit,
    enter,
    selectQuestion: setSelectedId,
    setDraft: (nextDraft) => {
      if (question) setQuestionDraft(agentId, question.id, nextDraft);
    },
  };
}

export function QuestionBatchBody<T extends QuestionDisplay>({
  batch,
  showAskedAt = false,
}: {
  batch: QuestionBatchState<T>;
  showAskedAt?: boolean;
}) {
  const { question, draft, pending, answerable, enter, setDraft, changed, error, feedback } = batch;
  if (!question) return null;
  return (
    <>
      <ScrollArea
        key={question.id}
        viewportClassName={cn(QUESTION_REGION_MAX_HEIGHT_CLASS, "overscroll-y-contain")}
        scrollbarClassName="py-2"
      >
        <QuestionRow
          question={question}
          draft={draft}
          pending={pending || !answerable}
          onEnter={enter}
          onDraftChange={setDraft}
          showAskedAt={showAskedAt}
        />
      </ScrollArea>
      {(changed || feedback?.changed === true) && <p role="status" className="px-4 pb-2 text-xs text-muted-foreground">The questions changed. Review them and submit again.</p>}
      {(error ?? feedback?.error) && <p role="alert" className="px-4 pb-2 text-xs text-destructive">{error ?? feedback?.error}</p>}
    </>
  );
}

export function QuestionBatchActions<T extends QuestionDisplay>({
  batch,
}: {
  batch: QuestionBatchState<T>;
}) {
  const { ordered, index, question, nextQuestion, pending, answerable, selectQuestion, submit } = batch;
  if (!question) return null;
  return (
    <>
      {ordered.length > 1 && (
        <nav aria-label="Question navigation" className={cn("items-center", FLEX)}>
          <Button
            variant="ghost"
            size="icon-xs"
            aria-label="Previous question"
            disabled={pending || index === 0}
            onClick={() => selectQuestion(ordered[index - 1].id)}
          >
            <ChevronLeft aria-hidden="true" />
          </Button>
          <span className="grid min-w-8 text-center text-xs tabular-nums text-muted-foreground">
            <span
              aria-hidden="true"
              className="invisible col-start-1 row-start-1 before:content-[attr(data-width-label)]"
              data-width-label={`${ordered.length} / ${ordered.length}`}
            />
            <span aria-live="polite" className="col-start-1 row-start-1">
              {`${index + 1} / ${ordered.length}`}
            </span>
          </span>
          <Button
            variant="ghost"
            size="icon-xs"
            aria-label="Next question"
            disabled={pending || !nextQuestion}
            onClick={() => selectQuestion(nextQuestion?.id ?? question.id)}
          >
            <ChevronRight aria-hidden="true" />
          </Button>
        </nav>
      )}
      <Button
        size="default"
        className="relative rounded-md px-3 disabled:bg-muted disabled:text-muted-foreground disabled:opacity-100"
        disabled={pending || !answerable || Boolean(nextQuestion)}
        aria-busy={pending}
        aria-label="Submit"
        onClick={() => void submit()}
      >
        <span className={pending ? "invisible" : undefined}>Submit</span>
        {pending && <LoaderCircle aria-hidden="true" className="absolute size-3.5 animate-spin" />}
      </Button>
    </>
  );
}

function QuestionRow({
  question,
  draft,
  pending,
  onDraftChange,
  onEnter,
  showAskedAt,
}: {
  question: QuestionDisplay;
  draft: QuestionDraft;
  pending: boolean;
  onDraftChange: (draft: QuestionDraft) => void;
  onEnter: () => void;
  showAskedAt: boolean;
}) {
  return (
    <article aria-label={question.title} className="space-y-3 px-4 pb-3 pt-4">
      <div className="space-y-1.5">
        <div className={cn("flex-wrap items-baseline justify-between gap-x-3", FLEX)}>
          <h4 className={cn("text-[15px] font-medium leading-snug break-words", MIN_W_0)}><ConversationMarkdown content={question.title} inline /></h4>
          {showAskedAt && (
            <ItemTimestamp
              iso={question.created_at}
              prefix="Asked "
              className="ml-auto whitespace-nowrap font-sans text-xs leading-normal text-muted-foreground"
            />
          )}
        </div>
        {question.content && (
          <div className="text-[13px] break-words text-muted-foreground">
            <ConversationMarkdown content={question.content} />
          </div>
        )}
      </div>
      <QuestionForm
        question={question.question}
        pending={pending}
        draft={draft}
        onDraftChange={onDraftChange}
        onEnter={onEnter}
      />
    </article>
  );
}
