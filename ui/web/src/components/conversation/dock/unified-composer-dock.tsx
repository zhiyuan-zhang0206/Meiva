"use client";

import { ChevronUp, CircleHelp, ListChecks, MessageSquareMore } from "lucide-react";
import { useEffect, useId, useMemo, useRef, useState } from "react";

import {
  QuestionBatchActions,
  QuestionBatchBody,
  useQuestionBatch,
  type QuestionBatchAnswer,
} from "@/components/notifications/questions-form";
import { AGENT_ACTIVITIES } from "@/components/agents/row-activity";
import { ownedBy, type DescendantNode } from "@/lib/agents/descendants";
import type {
  AgentStepsSnapshot,
  AgentUuid,
  LiveSchedule,
  LiveShell,
  PendingChatMessage,
  QuestionDisplay,
} from "@/lib/contracts/types";
import { useBrowser } from "@/lib/browser/browser-provider";
import { cn } from "@/lib/format/utils";
import { FLEX, MIN_W_0, OVERFLOW_HIDDEN } from "@/lib/layout/layout";
import type { ActivitySection } from "@/lib/state/store";
import { useWallNow, type QuestionSubmitFeedback } from "@/lib/transport/transport-context";

import { DescendantsDockPanel, SchedulesDockPanel, ShellsDockPanel, activityCount } from "./activity-panels";
import {
  PendingDockPanel,
  StepsDockPanel,
  pendingKey,
  userPending,
} from "./dock-panels";
import { keptDocks, type DockTabId } from "./kept-dock";
import type { AttachmentReader } from "@/components/content/attachments";

const EMPTY_STEPS: AgentStepsSnapshot = { goal: null, steps: [], updated_at: null, max_visible_items: 6 };
const NO_SHELLS: readonly LiveShell[] = [];
const NO_SCHEDULES: readonly LiveSchedule[] = [];
const NO_DESCENDANTS: readonly DescendantNode[] = [];
const NO_PENDING: readonly PendingChatMessage[] = [];
const NO_QUESTIONS: readonly never[] = [];
const NO_ANSWER = () => Promise.resolve({ kind: "settled" as const });
const NO_SETTLED = () => undefined;
const NO_CHANGED = () => undefined;

const tabClass = (selected: boolean, crowded: boolean) => cn(
  "h-7 shrink-0 items-center gap-1.5 rounded-md px-1.5 text-xs whitespace-nowrap cursor-pointer focus-visible:outline-2 focus-visible:-outline-offset-2",
  selected ? "bg-accent text-foreground font-medium" : "text-muted-foreground hover:bg-accent/60 hover:text-foreground",
  crowded && "@max-md:gap-1",
  FLEX,
);

export interface UnifiedComposerDockProps<T extends QuestionDisplay = QuestionDisplay> {
  readonly agentId: string | number;
  readonly maxWidthCss?: string;
  /** Absent until they have loaded. */
  readonly questions?: readonly T[];
  readonly questionsFailed?: boolean;
  readonly answerQuestions?: QuestionBatchAnswer<T>;
  readonly answerable?: boolean;
  readonly onQuestionsSettled?: (ids: number[]) => void | Promise<void>;
  readonly onQuestionsChanged?: (open: T[]) => void;
  readonly questionFeedback?: QuestionSubmitFeedback;
  readonly preservedDraftIds?: readonly number[];
  /** Absent until they have loaded, and while they cannot be read. */
  readonly steps?: AgentStepsSnapshot;
  readonly shells?: readonly LiveShell[];
  readonly schedules?: readonly LiveSchedule[];
  /** Where the Agent runs and by what: the place of its own schedules. */
  readonly machine?: string;
  readonly harness?: string;
  readonly descendants?: readonly DescendantNode[];
  /** Every active descendant, as the Host counts them: the one number shown for them, here and on the
   *  sidebar row. `descendants` may list fewer. */
  readonly descendantCount?: number;
  readonly pendingMessages?: readonly PendingChatMessage[];
  /** False until the conversation has loaded; its queued messages are not new arrivals. */
  readonly pendingReady?: boolean;
  readonly host?: AttachmentReader;
  readonly onSelectAgent?: (agent: AgentUuid) => void;
  /** Opens another Agent's activity, from its row of the tree. */
  readonly onShowActivity?: (agent: AgentUuid, section: ActivitySection) => void;
  /** Activity to open the dock on: a one-off request, dropped if the Agent has none of it. */
  readonly focusSection?: ActivitySection;
  /** The request is settled, whether or not the dock opened. */
  readonly onFocusSettled?: () => void;
}

export function UnifiedComposerDock<T extends QuestionDisplay = QuestionDisplay>({
  agentId,
  maxWidthCss,
  questions: loadedQuestions,
  questionsFailed = false,
  answerQuestions,
  answerable = true,
  onQuestionsSettled,
  onQuestionsChanged,
  questionFeedback,
  preservedDraftIds,
  steps,
  shells = NO_SHELLS,
  schedules = NO_SCHEDULES,
  machine,
  harness,
  descendants = NO_DESCENDANTS,
  descendantCount = 0,
  pendingMessages = NO_PENDING,
  pendingReady = true,
  host,
  onSelectAgent,
  onShowActivity,
  focusSection,
  onFocusSettled,
}: UnifiedComposerDockProps<T>) {
  const { session } = useBrowser();
  const wallNow = useWallNow();
  const [kept] = useState(() => keptDocks.read(session, String(agentId), wallNow()));
  const questions = loadedQuestions ?? NO_QUESTIONS;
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
  const shellsBelow = useMemo(() => ownedBy(descendants, (node) => node.shells), [descendants]);
  const schedulesBelow = useMemo(() => ownedBy(descendants, (node) => node.schedules), [descendants]);
  const activityCounts: Record<ActivitySection, number> = {
    shells: activityCount(shells, shellsBelow),
    descendants: descendantCount,
    schedules: activityCount(schedules, schedulesBelow),
  };
  // In the order of the sidebar row's icons.
  const activities = Object.values(AGENT_ACTIVITIES).filter(({ section }) => activityCounts[section] > 0);
  const hasPendingTab = queuedPending.length > 0;

  const visibleTabs: DockTabId[] = [];
  if (hasQuestionsTab) visibleTabs.push("questions");
  if (hasStepsTab) visibleTabs.push("steps");
  visibleTabs.push(...activities.map(({ section }) => section));
  if (hasPendingTab) visibleTabs.push("pending");

  const [selectedTab, setSelectedTab] = useState<DockTabId | null>(kept?.tab ?? null);
  const [expanded, setExpanded] = useState(kept?.open ?? false);
  const [questionsCollapsed, setQuestionsCollapsed] = useState(kept?.questionsCollapsed ?? false);
  const selectedLoaded =
    selectedTab === "questions" ? loadedQuestions !== undefined
    : selectedTab === "steps" ? steps !== undefined
    : selectedTab === "pending" ? pendingReady
    : true;
  // meiva:note
  // A dock left open waits, closed, for the tab it was open on to load: opening another tab first
  // would show the reader one they had not chosen.
  const waiting = selectedTab !== null && !visibleTabs.includes(selectedTab) && !selectedLoaded;
  const open = expanded && !waiting;

  // meiva:note
  // A message that newly joins the queue opens a collapsed dock on Pending. Ids already seen never
  // reopen it, so a manual collapse holds, and an open panel is never switched away. This runs ahead
  // of the question transitions so that a question arriving in the same frame keeps the selection.
  // A dock it opened closes again once the queue drains, unless the user has since used the toggle
  // or a tab, or a question has opened it in its own right.
  const [openedForPending, setOpenedForPending] = useState(kept?.forPending ?? false);
  if (openedForPending && pendingReady && queuedPending.length === 0) {
    setOpenedForPending(false);
    setExpanded(false);
  }
  const [seenPending, setSeenPending] = useState<ReadonlySet<string> | null>(null);
  if (pendingReady) {
    const unseen = queuedPending.filter((item) => !seenPending?.has(pendingKey(item)));
    if (seenPending === null || unseen.length > 0) {
      setSeenPending(new Set([...(seenPending ?? []), ...unseen.map(pendingKey)]));
      if (seenPending !== null && !open) {
        setSelectedTab("pending");
        setExpanded(true);
        setOpenedForPending(true);
      }
    }
  }

  // meiva:note
  // The first questions to load open the dock only if one of them was asked since the reader left.
  // After that, every time questions appear where there were none.
  const [leftQuestions, setLeftQuestions] = useState<readonly number[]>(kept?.questions ?? []);
  const [prevQuestionCount, setPrevQuestionCount] = useState(0);
  if (loadedQuestions && leftQuestions.length > 0) setLeftQuestions([]);
  if (prevQuestionCount !== questions.length) {
    setPrevQuestionCount(questions.length);
    if (prevQuestionCount === 0 && questions.some(({ id }) => !leftQuestions.includes(id))) {
      setSelectedTab("questions");
      if (!questionsCollapsed) {
        setExpanded(true);
        setOpenedForPending(false);
      }
    }
  }

  const [prevQuestionsFailed, setPrevQuestionsFailed] = useState(kept?.questionsFailed ?? false);
  if (prevQuestionsFailed !== questionsFailed) {
    setPrevQuestionsFailed(questionsFailed);
    if (!prevQuestionsFailed && questionsFailed) {
      setSelectedTab("questions");
      setExpanded(true);
      setOpenedForPending(false);
    }
  }

  const sectionToOpen = focusSection && visibleTabs.includes(focusSection) ? focusSection : null;
  const [openedSection, setOpenedSection] = useState<ActivitySection | null>(null);
  if (openedSection !== sectionToOpen) {
    setOpenedSection(sectionToOpen);
    if (sectionToOpen) {
      setSelectedTab(sectionToOpen);
      setExpanded(true);
      setOpenedForPending(false);
    }
  }
  const activityRef = useRef<HTMLElement>(null);
  useEffect(() => {
    if (!focusSection) return;
    if (openedSection) activityRef.current?.focus({ preventScroll: true });
    onFocusSettled?.();
  }, [focusSection, openedSection, onFocusSettled]);

  if (open && visibleTabs.length === 0) setExpanded(false);

  const openQuestions = loadedQuestions ? loadedQuestions.map(({ id }) => id).join() : leftQuestions.join();
  useEffect(() => {
    keptDocks.save(session, String(agentId), {
      open: expanded,
      tab: selectedTab,
      forPending: openedForPending,
      questionsCollapsed,
      questions: openQuestions === "" ? [] : openQuestions.split(",").map(Number),
      questionsFailed,
      savedAt: wallNow(),
    });
  }, [session, wallNow, agentId, expanded, selectedTab, openedForPending, questionsCollapsed, openQuestions, questionsFailed]);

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

  // meiva:note
  // Up to two named tabs fit beside the question actions on a phone. With more, a narrow dock shows
  // every tab as its icon and count and puts the actions on a line of their own above them.
  const crowded = visibleTabs.length > 2;
  const nameClass = cn(crowded && "@max-md:sr-only");

  const handleToggle = () => {
    setSelectedTab(activeTab);
    setExpanded(!open);
    setOpenedForPending(false);
    if (activeTab === "questions" && questions.length > 0) setQuestionsCollapsed(open);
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

  const showQuestionActions = open && activeTab === "questions" && questions.length > 0 && canAnswerQuestions;
  // meiva:note
  // A collapsed dock has no selected tab: the gray pill and `aria-selected` mark the tab whose panel
  // is open, so a closed bar never reads as permanently selected.
  const isSelected = (tab: DockTabId) => open && activeTab === tab;

  return (
    <section
      data-testid="composer-dock"
      data-composer-dock={open ? "open" : "closed"}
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
        className={cn("@container rounded-t-xl border border-b-0 border-border/80 bg-background", OVERFLOW_HIDDEN)}
      >
        <div
          id={panelId}
          ref={panelBodyRef}
          hidden={!open}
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
          {open && activeTab === "steps" && (
            <StepsDockPanel snapshot={steps ?? EMPTY_STEPS} expanded={open} />
          )}
          {open && activeTab === "shells" && (
            <ShellsDockPanel ref={activityRef} shells={shells} below={shellsBelow} />
          )}
          {open && activeTab === "descendants" && (
            <DescendantsDockPanel
              ref={activityRef}
              descendants={descendants}
              total={descendantCount}
              onSelectAgent={onSelectAgent}
              onShowActivity={onShowActivity}
            />
          )}
          {open && activeTab === "schedules" && (
            <SchedulesDockPanel
              ref={activityRef}
              schedules={schedules}
              machine={machine}
              harness={harness}
              below={schedulesBelow}
            />
          )}
          {open && activeTab === "pending" && (
            <PendingDockPanel items={queuedPending} host={host} />
          )}
        </div>
        <div className={cn("min-h-11 items-center gap-0.5 px-1.5 py-1.5", crowded && "@max-md:flex-wrap", FLEX)}>
          <button
            type="button"
            data-testid="composer-dock-toggle"
            aria-label={open ? "Collapse dock" : "Expand dock"}
            aria-expanded={open}
            aria-controls={panelId}
            onClick={handleToggle}
            className={cn(
              "h-7 w-7 shrink-0 items-center justify-center rounded-md text-muted-foreground hover:bg-muted hover:text-foreground focus-visible:outline-2 focus-visible:-outline-offset-2",
              FLEX,
            )}
          >
            <ChevronUp aria-hidden className={cn("size-4", open && "rotate-180")} />
          </button>
          <div
            className={cn(
              "overflow-x-auto overscroll-x-contain [scrollbar-width:none] [&::-webkit-scrollbar]:hidden",
              crowded && "@max-md:flex-1",
              MIN_W_0,
            )}
          >
            <div role="tablist" aria-label="Agent dock tabs" className={cn("w-max items-center gap-0.5", crowded && "@max-md:gap-0", FLEX)}>
              {hasQuestionsTab && (
                <button
                  type="button"
                  role="tab"
                  data-testid="dock-tab-questions"
                  aria-selected={isSelected("questions")}
                  onClick={() => handleSelectTab("questions")}
                  className={tabClass(isSelected("questions"), crowded)}
                >
                  <CircleHelp aria-hidden className="size-3.5 shrink-0" />
                  <span className={nameClass}>Questions</span>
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
                  className={tabClass(isSelected("steps"), crowded)}
                >
                  <ListChecks aria-hidden className="size-3.5 shrink-0" />
                  <span className={nameClass}>Steps</span>
                  <span className="tabular-nums">{`${doneCount}/${stepCount}`}</span>
                </button>
              )}
              {activities.map(({ section, label, Icon }) => (
                <button
                  key={section}
                  type="button"
                  role="tab"
                  data-testid={`dock-tab-${section}`}
                  aria-selected={isSelected(section)}
                  aria-label={label(activityCounts[section])}
                  onClick={() => handleSelectTab(section)}
                  className={tabClass(isSelected(section), crowded)}
                >
                  <Icon aria-hidden className="size-3.5 shrink-0" />
                  <span className="tabular-nums">{activityCounts[section]}</span>
                </button>
              ))}
              {hasPendingTab && (
                <button
                  type="button"
                  role="tab"
                  data-testid="dock-tab-pending"
                  aria-selected={isSelected("pending")}
                  onClick={() => handleSelectTab("pending")}
                  className={tabClass(isSelected("pending"), crowded)}
                >
                  <MessageSquareMore aria-hidden className="size-3.5 shrink-0" />
                  <span className={nameClass}>Pending</span>
                  <span className="tabular-nums">{queuedPending.length}</span>
                </button>
              )}
            </div>
          </div>
          {showQuestionActions && (
            <div
              className={cn(
                "ml-auto shrink-0 items-center gap-1",
                crowded && "@max-md:order-first @max-md:w-full @max-md:justify-end",
                FLEX,
              )}
            >
              <QuestionBatchActions batch={questionBatch} />
            </div>
          )}
        </div>
      </div>
    </section>
  );
}
