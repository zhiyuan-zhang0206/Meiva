"use client";

import { Bot, ChevronUp, CircleHelp, Clock, ListChecks, MessageSquareMore, SquareTerminal } from "lucide-react";
import { useId, useMemo, useRef, useState } from "react";

import {
  QuestionBatchActions,
  QuestionBatchBody,
  useQuestionBatch,
  type QuestionBatchAnswer,
} from "@/components/notifications/questions-form";
import type { DockDescendant } from "@/lib/agents/live-tree";
import type {
  AgentStepsSnapshot,
  AgentUuid,
  InspectorScheduleInfo,
  LiveShell,
  PendingChatMessage,
  QuestionDisplay,
} from "@/lib/contracts/types";
import { cn } from "@/lib/format/utils";
import { FLEX, MIN_W_0, OVERFLOW_HIDDEN } from "@/lib/layout/layout";
import { useStore } from "@/lib/state/store";
import type { QuestionSubmitFeedback } from "@/lib/transport/transport-context";

import {
  PendingDockPanel,
  RunningDockPanel,
  SchedulesDockPanel,
  StepsDockPanel,
  userPending,
  type AttachmentReader,
} from "./dock-panels";

type DockTabId = "questions" | "steps" | "running" | "schedules" | "pending";

const EMPTY_STEPS: AgentStepsSnapshot = { goal: null, steps: [], updated_at: null, max_visible_items: 6 };
const NO_SHELLS: readonly LiveShell[] = [];
const NO_DESCENDANTS: readonly DockDescendant[] = [];
const NO_SCHEDULES: readonly InspectorScheduleInfo[] = [];
const NO_PENDING: readonly PendingChatMessage[] = [];
const NO_QUESTIONS: readonly never[] = [];
const NO_ANSWER = () => Promise.resolve({ kind: "settled" as const });
const NO_SETTLED = () => undefined;
const NO_CHANGED = () => undefined;

const tabClass = (selected: boolean) => cn(
  "h-7 shrink-0 items-center gap-1.5 rounded-md px-1.5 text-xs whitespace-nowrap cursor-pointer focus-visible:outline-2 focus-visible:-outline-offset-2",
  selected ? "bg-accent text-foreground font-medium" : "text-muted-foreground hover:bg-accent/60 hover:text-foreground",
  FLEX,
);

function runningAriaLabel(shellCount: number, descendantCount: number): string {
  const parts: string[] = [];
  if (shellCount > 0) parts.push(shellCount === 1 ? "1 running shell" : `${shellCount} running shells`);
  if (descendantCount > 0) parts.push(descendantCount === 1 ? "1 active descendant" : `${descendantCount} active descendants`);
  return parts.join(", ");
}

export interface UnifiedComposerDockProps<T extends QuestionDisplay = QuestionDisplay> {
  readonly agentId: string | number;
  readonly maxWidthCss?: string;
  readonly questions?: readonly T[];
  readonly questionsFailed?: boolean;
  readonly answerQuestions?: QuestionBatchAnswer<T>;
  readonly answerable?: boolean;
  readonly onQuestionsSettled?: (ids: number[]) => void | Promise<void>;
  readonly onQuestionsChanged?: (open: T[]) => void;
  readonly questionFeedback?: QuestionSubmitFeedback;
  readonly preservedDraftIds?: readonly number[];
  readonly steps?: AgentStepsSnapshot;
  /** The agent is running now; the timeline shows its Working header. */
  readonly working?: boolean;
  readonly shells?: readonly LiveShell[];
  readonly descendants?: readonly DockDescendant[];
  readonly schedules?: readonly InspectorScheduleInfo[];
  readonly pendingMessages?: readonly PendingChatMessage[];
  /** False until the conversation has loaded; its queued messages are not new arrivals. */
  readonly pendingReady?: boolean;
  readonly host?: AttachmentReader;
  readonly onSelectAgent?: (agent: AgentUuid) => void;
}

export function UnifiedComposerDock<T extends QuestionDisplay = QuestionDisplay>({
  agentId,
  maxWidthCss,
  questions = NO_QUESTIONS,
  questionsFailed = false,
  answerQuestions,
  answerable = true,
  onQuestionsSettled,
  onQuestionsChanged,
  questionFeedback,
  preservedDraftIds,
  steps,
  working = false,
  shells = NO_SHELLS,
  descendants = NO_DESCENDANTS,
  schedules = NO_SCHEDULES,
  pendingMessages = NO_PENDING,
  pendingReady = true,
  host,
  onSelectAgent,
}: UnifiedComposerDockProps<T>) {
  const questionsCollapsed = useStore((s) => Boolean(s.questionPanelCollapsed[agentId]));
  const toggleQuestionPanel = useStore((s) => s.toggleQuestionPanel);
  const panelId = useId();
  const panelBodyRef = useRef<HTMLDivElement>(null);

  const queuedPending = useMemo(() => userPending(pendingMessages), [pendingMessages]);
  const hasQuestionsTab = questions.length > 0 || questionsFailed;
  const stepCount = steps?.steps.length ?? 0;
  const doneCount = useMemo(
    () => (steps?.steps ?? []).filter((step) => step.status === "done").length,
    [steps],
  );
  const hasStepsTab = stepCount > 0;
  const hasRunningTab = shells.length > 0 || descendants.length > 0;
  const hasSchedulesTab = schedules.length > 0;
  const hasPendingTab = queuedPending.length > 0;

  const visibleTabs: DockTabId[] = [];
  if (hasQuestionsTab) visibleTabs.push("questions");
  if (hasStepsTab) visibleTabs.push("steps");
  if (hasRunningTab) visibleTabs.push("running");
  if (hasSchedulesTab) visibleTabs.push("schedules");
  if (hasPendingTab) visibleTabs.push("pending");

  const [selectedTab, setSelectedTab] = useState<DockTabId | null>(() => {
    if (hasQuestionsTab) return "questions";
    return visibleTabs[0] ?? null;
  });
  const [expanded, setExpanded] = useState<boolean>(() => {
    if (questions.length > 0) return !questionsCollapsed;
    if (questionsFailed) return true;
    return false;
  });

  // meiva:note
  // A message that newly joins the queue opens a collapsed dock on Pending. Ids already seen never
  // reopen it, so a manual collapse holds, and an open panel is never switched away. This runs ahead
  // of the question transitions so that a question arriving in the same frame keeps the selection.
  // A dock it opened closes again once the queue drains, unless the user has since used the toggle
  // or a tab, or a question has opened it in its own right.
  const [openedForPending, setOpenedForPending] = useState(false);
  if (openedForPending && pendingReady && queuedPending.length === 0) {
    setOpenedForPending(false);
    setExpanded(false);
  }
  const [seenPending, setSeenPending] = useState<ReadonlySet<number> | null>(null);
  if (pendingReady) {
    const unseen = queuedPending.filter((item) => !seenPending?.has(item.id));
    if (seenPending === null || unseen.length > 0) {
      setSeenPending(new Set([...(seenPending ?? []), ...unseen.map((item) => item.id)]));
      if (seenPending !== null && !expanded) {
        setSelectedTab("pending");
        setExpanded(true);
        setOpenedForPending(true);
      }
    }
  }

  const [prevQuestionCount, setPrevQuestionCount] = useState(questions.length);
  if (prevQuestionCount !== questions.length) {
    setPrevQuestionCount(questions.length);
    if (prevQuestionCount === 0 && questions.length > 0) {
      setSelectedTab("questions");
      if (!questionsCollapsed) {
        setExpanded(true);
        setOpenedForPending(false);
      }
    }
  }

  const [prevQuestionsFailed, setPrevQuestionsFailed] = useState(questionsFailed);
  if (prevQuestionsFailed !== questionsFailed) {
    setPrevQuestionsFailed(questionsFailed);
    if (!prevQuestionsFailed && questionsFailed) {
      setSelectedTab("questions");
      setExpanded(true);
      setOpenedForPending(false);
    }
  }

  const [prevTabCount, setPrevTabCount] = useState(visibleTabs.length);
  if (prevTabCount !== visibleTabs.length) {
    setPrevTabCount(visibleTabs.length);
    if (prevTabCount > 0 && visibleTabs.length === 0) {
      setExpanded(false);
    }
  }

  const activeTab: DockTabId | null = selectedTab !== null && visibleTabs.includes(selectedTab)
    ? selectedTab
    : (visibleTabs[0] ?? null);

  const canAnswerQuestions = Boolean(answerQuestions && onQuestionsSettled && onQuestionsChanged);
  const questionBatch = useQuestionBatch<T>({
    agentId,
    questions,
    answer: answerQuestions ?? NO_ANSWER,
    answerable,
    onSettled: onQuestionsSettled ?? NO_SETTLED,
    onChanged: onQuestionsChanged ?? NO_CHANGED,
    feedback: questionFeedback,
    preservedDraftIds,
    rootRef: panelBodyRef,
  });

  if (visibleTabs.length === 0) return null;

  const syncQuestionDisclosure = (nextExpanded: boolean) => {
    if (nextExpanded && questionsCollapsed) toggleQuestionPanel(agentId);
    else if (!nextExpanded && !questionsCollapsed) toggleQuestionPanel(agentId);
  };

  const handleToggle = () => {
    const nextExpanded = !expanded;
    setExpanded(nextExpanded);
    setOpenedForPending(false);
    if (activeTab === "questions" && questions.length > 0) {
      syncQuestionDisclosure(nextExpanded);
    }
  };

  const handleSelectTab = (tab: DockTabId) => {
    if (tab === activeTab) {
      handleToggle();
      return;
    }
    setSelectedTab(tab);
    setExpanded(true);
    setOpenedForPending(false);
  };

  const showQuestionActions = expanded && activeTab === "questions" && questions.length > 0 && canAnswerQuestions;
  // meiva:note
  // A collapsed dock has no selected tab: the gray pill and `aria-selected` mark the tab whose panel
  // is open, so a closed bar never reads as permanently selected.
  const isSelected = (tab: DockTabId) => expanded && activeTab === tab;

  return (
    <section
      data-testid="composer-dock"
      data-composer-dock={expanded ? "open" : "closed"}
      aria-label="Agent dock"
      // meiva:note
      // The dock is in flow above the composer, so its open panel grows the measured bottom dock and
      // the timeline keeps the tail clear of it. It sits flat on the composer's top rule with no drop
      // shadow: `-mb-0.5` cancels the composer's `pt-0.5`, so the card's open bottom edge rests on
      // that rule.
      // meiva:link ui/web/src/docs/frontend-components/timeline-view/send-anchor.md
      className="pointer-events-auto relative z-30 mx-auto -mb-0.5 w-full bg-background px-4"
      style={maxWidthCss ? { maxWidth: maxWidthCss } : undefined}
    >
      <div
        data-testid="composer-dock-card"
        className={cn("rounded-t-xl border border-b-0 border-border/80 bg-background", OVERFLOW_HIDDEN)}
      >
        <div
          id={panelId}
          ref={panelBodyRef}
          hidden={!expanded}
          className="border-b border-border/40"
        >
          {hasQuestionsTab && (
            <div hidden={activeTab !== "questions"}>
              {questionsFailed && (
                <p role="status" className="px-4 py-2.5 text-xs text-muted-foreground">
                  {"Could not load pending questions."}
                </p>
              )}
              {questions.length > 0 && canAnswerQuestions && (
                <QuestionBatchBody batch={questionBatch} showAskedAt />
              )}
            </div>
          )}
          {expanded && activeTab === "steps" && (
            <StepsDockPanel snapshot={steps ?? EMPTY_STEPS} expanded={expanded} working={working} />
          )}
          {expanded && activeTab === "running" && (
            <RunningDockPanel shells={shells} descendants={descendants} onSelectAgent={onSelectAgent} />
          )}
          {expanded && activeTab === "schedules" && (
            <SchedulesDockPanel schedules={schedules} />
          )}
          {expanded && activeTab === "pending" && (
            <PendingDockPanel items={queuedPending} host={host} />
          )}
        </div>
        <div className={cn("min-h-11 items-center gap-0.5 px-1.5 py-1.5", FLEX)}>
          <button
            type="button"
            data-testid="composer-dock-toggle"
            aria-label={expanded ? "Collapse dock" : "Expand dock"}
            aria-expanded={expanded}
            aria-controls={panelId}
            onClick={handleToggle}
            className={cn(
              "h-7 w-7 shrink-0 items-center justify-center rounded-md text-muted-foreground hover:bg-muted hover:text-foreground focus-visible:outline-2 focus-visible:-outline-offset-2",
              FLEX,
            )}
          >
            <ChevronUp aria-hidden className={cn("size-4", expanded && "rotate-180")} />
          </button>
          <div
            className={cn(
              "overflow-x-auto overscroll-x-contain [scrollbar-width:none] [&::-webkit-scrollbar]:hidden",
              MIN_W_0,
            )}
          >
            <div role="tablist" aria-label="Agent dock tabs" className={cn("w-max items-center gap-0.5", FLEX)}>
              {hasQuestionsTab && (
                <button
                  type="button"
                  role="tab"
                  data-testid="dock-tab-questions"
                  aria-selected={isSelected("questions")}
                  onClick={() => handleSelectTab("questions")}
                  className={tabClass(isSelected("questions"))}
                >
                  <CircleHelp aria-hidden className="size-3.5 shrink-0" />
                  <span>Questions</span>
                  {questions.length > 0 && <span className="tabular-nums">{questions.length}</span>}
                </button>
              )}
              {hasStepsTab && (
                <button
                  type="button"
                  role="tab"
                  data-testid="dock-tab-steps"
                  aria-selected={isSelected("steps")}
                  onClick={() => handleSelectTab("steps")}
                  className={tabClass(isSelected("steps"))}
                >
                  <ListChecks aria-hidden className="size-3.5 shrink-0" />
                  <span>Steps</span>
                  <span className="tabular-nums">{`${doneCount}/${stepCount}`}</span>
                </button>
              )}
              {hasRunningTab && (
                <button
                  type="button"
                  role="tab"
                  data-testid="dock-tab-running"
                  aria-selected={isSelected("running")}
                  aria-label={runningAriaLabel(shells.length, descendants.length)}
                  onClick={() => handleSelectTab("running")}
                  className={tabClass(isSelected("running"))}
                >
                  {shells.length > 0 && (
                    <span className={cn("items-center gap-1", FLEX)}>
                      <SquareTerminal aria-hidden className="size-3.5 shrink-0" />
                      <span className="tabular-nums">{shells.length}</span>
                    </span>
                  )}
                  {shells.length > 0 && descendants.length > 0 && (
                    <span aria-hidden className="text-muted-foreground/60">·</span>
                  )}
                  {descendants.length > 0 && (
                    <span className={cn("items-center gap-1", FLEX)}>
                      <Bot aria-hidden className="size-3.5 shrink-0" />
                      <span className="tabular-nums">{descendants.length}</span>
                    </span>
                  )}
                </button>
              )}
              {hasSchedulesTab && (
                <button
                  type="button"
                  role="tab"
                  data-testid="dock-tab-schedules"
                  aria-selected={isSelected("schedules")}
                  onClick={() => handleSelectTab("schedules")}
                  className={tabClass(isSelected("schedules"))}
                >
                  <Clock aria-hidden className="size-3.5 shrink-0" />
                  <span>Schedules</span>
                  <span className="tabular-nums">{schedules.length}</span>
                </button>
              )}
              {hasPendingTab && (
                <button
                  type="button"
                  role="tab"
                  data-testid="dock-tab-pending"
                  aria-selected={isSelected("pending")}
                  onClick={() => handleSelectTab("pending")}
                  className={tabClass(isSelected("pending"))}
                >
                  <MessageSquareMore aria-hidden className="size-3.5 shrink-0" />
                  <span>Pending</span>
                  <span className="tabular-nums">{queuedPending.length}</span>
                </button>
              )}
            </div>
          </div>
          {showQuestionActions && (
            <div className={cn("ml-auto shrink-0 items-center gap-1", FLEX)}>
              <QuestionBatchActions batch={questionBatch} />
            </div>
          )}
        </div>
      </div>
    </section>
  );
}
