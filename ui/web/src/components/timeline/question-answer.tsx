"use client";

import { Check, ChevronDown } from "lucide-react";
import { useId, useMemo, useState } from "react";

import { ConversationMarkdown } from "@/components/content/markdown";
import { cn } from "@/lib/format/utils";
import { FLEX, MIN_W_0 } from "@/lib/layout/layout";

import { parseQuestionAnswer, type AnsweredOption, type QuestionReply } from "./model/question-answer";

const MUTED_LINE = "text-[13px] leading-5 text-muted-foreground";

function Options({ options }: { options: readonly AnsweredOption[] }) {
  const listId = useId();
  const [expanded, setExpanded] = useState(false);
  return (
    <div className="mt-1">
      <button
        type="button"
        aria-expanded={expanded}
        aria-controls={listId}
        className="inline-flex cursor-pointer items-center gap-1 rounded-sm text-xs leading-5 text-muted-foreground hover:text-foreground focus-visible:outline-2 focus-visible:outline-ring"
        onClick={() => setExpanded((value) => !value)}
      >
        {`Options (${options.length})`}
        <ChevronDown aria-hidden="true" className={cn("size-3", expanded && "rotate-180")} />
      </button>
      <ol id={listId} hidden={!expanded} className="mt-1 space-y-1.5 text-[13px] leading-5">
        {expanded ? options.map((option, index) => (
          <li key={index} className={cn("items-start gap-1.5", FLEX)}>
            <span className="w-3.5 shrink-0 pt-[3px]">
              {option.selected ? <Check role="img" aria-label="Selected" className="size-3.5" /> : null}
            </span>
            <span className="shrink-0 text-muted-foreground tabular-nums">{index + 1}.</span>
            <div className={MIN_W_0}>
              <div className={option.selected ? "font-medium" : undefined}>
                <ConversationMarkdown content={option.label} inline />
              </div>
              {option.description !== null ? (
                <div className="text-xs leading-[18px] text-muted-foreground">
                  <ConversationMarkdown content={option.description} inline />
                </div>
              ) : null}
            </div>
          </li>
        )) : null}
      </ol>
    </div>
  );
}

function Reply({ reply }: { reply: QuestionReply }) {
  if (reply.kind === "skipped") return <div className={MUTED_LINE}>Skipped</div>;
  if (reply.kind === "text") return <ConversationMarkdown content={reply.text} />;
  const { options, comment } = reply;
  const selected = options.filter((option) => option.selected);
  const more = options.length > selected.length || options.some((option) => option.description !== null);
  return (
    <>
      {selected.map((option, index) => (
        <div key={index} className="font-medium"><ConversationMarkdown content={option.label} inline /></div>
      ))}
      {selected.length === 0 && comment === null ? <div className={MUTED_LINE}>None selected</div> : null}
      {comment !== null ? <ConversationMarkdown content={comment} /> : null}
      {more ? <Options options={options} /> : null}
    </>
  );
}

// meiva:note
// What the user answered, in their own bubble: each question with the chosen labels and the note,
// and the full list of options one click away. A text the page cannot read stays whole as Markdown.
// meiva:link ui/web/src/docs/frontend-components/timeline-view/question-answers.md
export function QuestionAnswerBody({ payload }: { payload: string }) {
  const questions = useMemo(() => parseQuestionAnswer(payload), [payload]);
  if (questions === null) return <ConversationMarkdown content={payload} />;
  return (
    <div data-testid="question-answer" className="divide-y divide-border">
      {questions.map(({ id, title, reply }, index) => (
        <section key={index} className="py-2.5 first:pt-0 last:pb-0">
          <div className={cn("mb-0.5", MUTED_LINE)}>
            <span className="mr-1.5 tabular-nums opacity-70">#{id}</span>
            <ConversationMarkdown content={title} inline />
          </div>
          <Reply reply={reply} />
        </section>
      ))}
    </div>
  );
}
