"use client";

import { useQueryClient } from "@tanstack/react-query";
import { ChevronUp } from "lucide-react";
import { useId } from "react";
import { useTranslations } from "next-intl";

import { QuestionBatchForm, type QuestionBatchAnswer } from "@/components/notifications/questions-form";
import type { QuestionDisplay, QuestionItem } from "@/lib/contracts/types";
import { cn } from "@/lib/format/utils";
import { FLEX, OVERFLOW_HIDDEN } from "@/lib/layout/layout";
import { invalidateOpenQuestions, replaceAgentQuestions } from "@/lib/notifications/use-questions";
import { useStore } from "@/lib/state/store";
import { useApi } from "@/lib/transport/transport-context";

// meiva:note
// The panel reserves a single row above the composer so opening it can
// reveal the current question without resizing the timeline.
// meiva:link ui/web/src/docs/frontend-state/shared-context/questions.md
export function PendingQuestions({ agentId, questions, failed, maxWidthCss }: {
  agentId: number;
  questions: readonly QuestionItem[];
  failed: boolean;
  maxWidthCss?: string;
}) {
  const cache = useQueryClient();
  const api = useApi();
  return <QuestionPanel
    agentId={agentId} questions={questions} failed={failed} maxWidthCss={maxWidthCss}
    answer={(body, key) => api.answerQuestions(agentId, body, key)}
    onSettled={() => invalidateOpenQuestions(cache)}
    onChanged={(open) => replaceAgentQuestions(cache, agentId, open)}
  />;
}

export function QuestionPanel<T extends QuestionDisplay>({
  agentId, questions, failed, maxWidthCss, answer, onSettled, onChanged, answerable,
}: {
  agentId: string | number;
  questions: readonly T[];
  failed: boolean;
  maxWidthCss?: string;
  answer: QuestionBatchAnswer<T>;
  answerable?: boolean;
  onSettled: (ids: number[]) => void | Promise<void>;
  onChanged: (open: T[]) => void;
}) {
  const t = useTranslations("questionDetail");
  const expanded = useStore((s) => !s.questionPanelCollapsed[agentId]);
  const toggleQuestionPanel = useStore((s) => s.toggleQuestionPanel);
  const contentId = useId();
  if (!questions.length && !failed) return null;
  const label = t("pendingQuestions", { count: questions.length });
  return (
    <section
      data-testid="pending-questions"
      data-question-panel={expanded && questions.length > 0 ? "open" : "closed"}
      aria-label={label}
      className="pointer-events-auto relative z-30 mx-auto h-[54px] w-full bg-background"
      style={maxWidthCss ? { maxWidth: maxWidthCss } : undefined}
    >
      <div className={cn(
          "absolute inset-x-4 bottom-2 rounded-xl border border-border/80 bg-background shadow-md dark:shadow-black/30",
          OVERFLOW_HIDDEN,
        )}>
        {failed && <p role="status" className="px-4 py-2.5 text-xs text-muted-foreground">{t("questionsUnavailable")}</p>}
        {questions.length > 0 && (
          <>
            <div id={contentId}>
              <QuestionBatchForm
                agentId={agentId}
                questions={questions}
                expanded={expanded}
                answer={answer}
                answerable={answerable}
                onSettled={onSettled}
                onChanged={onChanged}
              />
            </div>
            <button
              type="button"
              aria-label={label}
              aria-expanded={expanded}
              aria-controls={contentId}
              onClick={() => toggleQuestionPanel(agentId)}
              className={cn(
                "absolute bottom-1.5 left-1.5 h-8 items-center gap-2 rounded-md px-2.5 text-xs font-medium text-muted-foreground hover:bg-muted hover:text-foreground focus-visible:outline-2 focus-visible:-outline-offset-2",
                FLEX,
              )}
            >
              <ChevronUp
                aria-hidden
                className={cn("size-4", expanded && "rotate-180")}
              />
              {!expanded && <span>{label}</span>}
            </button>
          </>
        )}
      </div>
    </section>
  );
}
