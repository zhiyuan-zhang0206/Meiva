"use client";

import { ChevronLeft, ChevronRight, LoaderCircle } from "lucide-react";
import { useEffect, useMemo, useRef, useState } from "react";
import { useTranslations } from "next-intl";

import { ChatMarkdown } from "@/components/content/markdown";
import { Button } from "@/components/ui/button";
import { ScrollArea } from "@/components/ui/scroll-area";
import { errMsg } from "@/lib/contracts/errors";
import type { AnswerQuestions, QuestionDisplay, QuestionItem } from "@/lib/contracts/types";
import { useTimeFormat } from "@/lib/format/use-time-format";
import { cn } from "@/lib/format/utils";
import { FLEX, QUESTION_REGION_MAX_HEIGHT_CLASS } from "@/lib/layout/layout";
import { newOperationKey } from "@/lib/transport/operation-key";
import { useApi } from "@/lib/transport/transport-context";

import { EMPTY_DRAFT, type QuestionDraft } from "@/lib/state/question-drafts-plan";
import { useStore } from "@/lib/state/store";

import { QuestionForm, answerFromDraft } from "./question-form";

// meiva:note
// Enter on a question that is not the last moves to the next one and puts the caret in its answer;
// Enter on the last one is Submit (user ruling 2026-11-20).
// Submit on the last page resolves the whole open set in question ID order.
// Empty drafts are sent as ID-only results. If the set changes, the server
// returns the latest questions and the caller keeps drafts that are still open.
// A retry of the same batch reuses its operation key.
// meiva:link meiva_builtins/plugins/meiva_fleet/docs/questions.md
export function QuestionsForm({
  agentId,
  questions,
  expanded = true,
  onSettled,
  onChanged,
  className,
}: {
  agentId: number;
  questions: readonly QuestionItem[];
  expanded?: boolean;
  onSettled: (ids: number[]) => void | Promise<void>;
  onChanged: (open: QuestionItem[]) => void;
  className?: string;
}) {
  const client = useApi();
  return <QuestionBatchForm
    agentId={agentId} questions={questions} expanded={expanded}
    onSettled={onSettled} onChanged={onChanged} className={className}
    answer={(body, key) => client.answerQuestions(agentId, body, key)}
  />;
}

export type QuestionBatchAnswer<T extends QuestionDisplay> = (
  body: AnswerQuestions, key: string,
) => Promise<{ kind: "settled" } | { kind: "changed"; open: T[] }>;

export function QuestionBatchForm<T extends QuestionDisplay>({
  agentId, questions, answer, expanded = true, onSettled, onChanged, className, answerable = true,
}: {
  agentId: string | number;
  questions: readonly T[];
  answer: QuestionBatchAnswer<T>;
  answerable?: boolean;
  expanded?: boolean;
  onSettled: (ids: number[]) => void | Promise<void>;
  onChanged: (open: T[]) => void;
  className?: string;
}) {
  const t = useTranslations("questionDetail");
  const { formatAbsolute, formatShort } = useTimeFormat();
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
  // A question that is no longer open leaves no draft behind.
  const openIds = useMemo(() => ordered.map((q) => q.id), [ordered]);
  useEffect(() => {
    pruneQuestionDrafts(agentId, openIds);
  }, [agentId, openIds, pruneQuestionDrafts]);

  const index = Math.max(0, ordered.findIndex((q) => q.id === selectedId));
  const question = ordered.at(index);
  const rootRef = useRef<HTMLDivElement>(null);
  const focusAnswer = useRef(false);
  const shownId = question?.id;
  useEffect(() => {
    if (!focusAnswer.current) return;
    focusAnswer.current = false;
    rootRef.current?.querySelector<HTMLTextAreaElement>("article textarea")?.focus();
  }, [shownId]);
  if (!question) return null;
  const nextQuestion = ordered.at(index + 1);
  const draft = draftOf(question.id);
  const askedAt = t("askedAt", { time: formatAbsolute(question.created_at) });

  const submit = async () => {
    if (!answerable || nextQuestion || inFlight.current) return;
    const body: AnswerQuestions = {
      expected_ids: openIds,
      results: ordered.map((q) => {
        const answer = answerFromDraft(q.question, draftOf(q.id));
        return answer ? { id: q.id, answer } : { id: q.id };
      }),
    };
    inFlight.current = true;
    setPending(true);
    setError(null);
    setChanged(false);
    try {
      const intent = JSON.stringify({ agentId, body });
      if (attempt.current?.intent !== intent) attempt.current = { intent, key: newOperationKey() };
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
      setError(t("failed", { verb: t("submit"), msg: errMsg(e) }));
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

  return (
    <div ref={rootRef} className={cn("text-[13px]", className)}>
      <div hidden={!expanded}>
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
            onDraftChange={(nextDraft) => setQuestionDraft(agentId, question.id, nextDraft)}
          />
        </ScrollArea>
        {changed && <p role="status" className="px-4 pb-2 text-xs text-muted-foreground">{t("questionsChanged")}</p>}
        {error && <p role="alert" className="px-4 pb-2 text-xs text-destructive">{error}</p>}
      </div>
      <div className={cn("min-h-11 items-center gap-2 py-1.5", expanded ? "pl-11 pr-1.5" : "pl-11 pr-4 justify-end", FLEX)}>
        <time
          dateTime={question.created_at}
          title={askedAt}
          className="whitespace-nowrap text-xs tabular-nums text-muted-foreground"
        >
          <span className="sr-only">{askedAt}</span>
          <span aria-hidden="true">{formatShort(question.created_at)}</span>
        </time>
        <div hidden={!expanded} className={cn("ml-auto items-center gap-1", expanded && FLEX)}>
          {ordered.length > 1 && (
            <nav aria-label={t("questionNavigation")} className={cn("items-center", FLEX)}>
              <Button
                variant="ghost"
                size="icon-xs"
                aria-label={t("previousQuestion")}
                disabled={pending || index === 0}
                onClick={() => setSelectedId(ordered[index - 1].id)}
              >
                <ChevronLeft aria-hidden="true" />
              </Button>
              <span className="grid min-w-8 text-center text-xs tabular-nums text-muted-foreground">
                <span
                  aria-hidden="true"
                  className="invisible col-start-1 row-start-1 before:content-[attr(data-width-label)]"
                  data-width-label={t("questionPosition", { current: ordered.length, total: ordered.length })}
                />
                <span aria-live="polite" className="col-start-1 row-start-1">
                  {t("questionPosition", { current: index + 1, total: ordered.length })}
                </span>
              </span>
              <Button
                variant="ghost"
                size="icon-xs"
                aria-label={t("nextQuestion")}
                disabled={pending || !nextQuestion}
                onClick={() => setSelectedId(nextQuestion?.id ?? question.id)}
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
            aria-label={t("submit")}
            onClick={() => void submit()}
          >
            <span className={pending ? "invisible" : undefined}>{t("submit")}</span>
            {pending && <LoaderCircle aria-hidden="true" className="absolute size-3.5 animate-spin" />}
          </Button>
        </div>
      </div>
    </div>
  );
}

function QuestionRow({
  question,
  draft,
  pending,
  onDraftChange,
  onEnter,
}: {
  question: QuestionDisplay;
  draft: QuestionDraft;
  pending: boolean;
  onDraftChange: (draft: QuestionDraft) => void;
  onEnter: () => void;
}) {
  return (
    <article aria-label={question.title} className="space-y-3 px-4 pb-3 pt-4">
      <div className="space-y-1.5">
        <h4 className="text-[15px] font-medium leading-snug break-words"><ChatMarkdown content={question.title} inline /></h4>
        {question.content && (
          <div className="text-[13px] break-words text-muted-foreground">
            <ChatMarkdown content={question.content} />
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
