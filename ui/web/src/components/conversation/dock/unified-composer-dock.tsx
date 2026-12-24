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
import { flattenDescendants, type DescendantNode } from "@/lib/agents/descendants";
import { useBrowser } from "@/lib/browser/browser-provider";
import type {
  AgentStepsSnapshot,
  AgentUuid,
  LiveSchedule,
  LiveShell,
  PendingChatMessage,
  QuestionDisplay,
} from "@/lib/contracts/types";
import { cn } from "@/lib/format/utils";
import { FLEX, MIN_W_0, OVERFLOW_HIDDEN } from "@/lib/layout/layout";
import { useStore, type ActivitySection } from "@/lib/state/store";
import type { QuestionSubmitFeedback } from "@/lib/transport/transport-context";

import { BackgroundDockPanel, DescendantsDockPanel, descendantActivity } from "./activity-panels";
import {
  PendingDockPanel,
  StepsDockPanel,
  pendingKey,
  userPending,
} from "./dock-panels";
import type { AttachmentReader } from "@/components/content/attachments";

type DockTabId = "questions" | "steps" | "background" | "descendants" | "pending";

const ACTIVITY_TAB: Record<ActivitySection, DockTabId> = {
  shells: "background",
  schedules: "background",
  descendants: "descendants",
};

const EMPTY_STEPS: AgentStepsSnapshot = { goal: null, steps: [], updated_at: null, max_visible_items: 6 };
const NO_SHELLS: readonly LiveShell[] = [];
const NO_SCHEDULES: readonly LiveSchedule[] = [];
const NO_DESCENDANTS: readonly DescendantNode[] = [];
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

function ActivityTabCount({ activity, count }: { activity: ActivitySection; count: number }) {
  if (count === 0) return null;
  const { Icon } = AGENT_ACTIVITIES[activity];
  return (
    <span className={cn("items-center gap-1", FLEX)}>
      <Icon aria-hidden className="size-3.5 shrink-0" />
      <span className="tabular-nums">{count}</span>
    </span>
  );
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
  readonly shells?: readonly LiveShell[];
  readonly schedules?: readonly LiveSchedule[];
  /** Where the Agent runs and by what: the place of its own schedules. */
  readonly machine?: string;
  readonly harness?: string;
  readonly descendants?: readonly DescendantNode[];
  /** Every active descendant, as the Host counts them; `descendants` may list fewer. */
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
  questions = NO_QUESTIONS,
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
  const below = useMemo(() => descendantActivity(descendants), [descendants]);
  const shellCount = shells.length + below.shellCount;
  const scheduleCount = schedules.length + below.scheduleCount;
  const activeDescendantCount = useMemo(
    () => Math.max(descendantCount, flattenDescendants(descendants).length),
    [descendantCount, descendants],
  );
  const hasBackgroundTab = shellCount > 0 || scheduleCount > 0;
  const hasDescendantsTab = activeDescendantCount > 0;
  const hasPendingTab = queuedPending.length > 0;

  const visibleTabs: DockTabId[] = [];
  if (hasQuestionsTab) visibleTabs.push("questions");
  if (hasStepsTab) visibleTabs.push("steps");
  if (hasBackgroundTab) visibleTabs.push("background");
  if (hasDescendantsTab) visibleTabs.push("descendants");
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
  const [seenPending, setSeenPending] = useState<ReadonlySet<string> | null>(null);
  if (pendingReady) {
    const unseen = queuedPending.filter((item) => !seenPending?.has(pendingKey(item)));
    if (seenPending === null || unseen.length > 0) {
      setSeenPending(new Set([...(seenPending ?? []), ...unseen.map(pendingKey)]));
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

  const sectionCounts = { shells: shellCount, schedules: scheduleCount, descendants: activeDescendantCount };
  const sectionToOpen = focusSection && sectionCounts[focusSection] > 0 ? focusSection : null;
  const [openedSection, setOpenedSection] = useState<ActivitySection | null>(null);
  if (openedSection !== sectionToOpen) {
    setOpenedSection(sectionToOpen);
    if (sectionToOpen) {
      setSelectedTab(ACTIVITY_TAB[sectionToOpen]);
      setExpanded(true);
      setOpenedForPending(false);
    }
  }
  const { view } = useBrowser();
  const activityRef = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!focusSection) return;
    const section = openedSection
      ? activityRef.current?.querySelector<HTMLElement>(`[data-activity-section="${openedSection}"]`)
      : null;
    if (section) {
      section.focus({ preventScroll: true });
      view.scrollIntoView(section, "start");
    }
    onFocusSettled?.();
  }, [focusSection, openedSection, onFocusSettled, view]);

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
            <StepsDockPanel snapshot={steps ?? EMPTY_STEPS} expanded={expanded} />
          )}
          {expanded && activeTab === "background" && (
            <BackgroundDockPanel
              ref={activityRef}
              shells={shells}
              schedules={schedules}
              machine={machine}
              harness={harness}
              descendants={descendants}
            />
          )}
          {expanded && activeTab === "descendants" && (
            <DescendantsDockPanel
              ref={activityRef}
              descendants={descendants}
              total={activeDescendantCount}
              onSelectAgent={onSelectAgent}
              onShowActivity={onShowActivity}
            />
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
              {hasBackgroundTab && (
                <button
                  type="button"
                  role="tab"
                  data-testid="dock-tab-background"
                  aria-selected={isSelected("background")}
                  aria-label={[
                    shellCount > 0 ? AGENT_ACTIVITIES.shells.label(shellCount) : null,
                    scheduleCount > 0 ? AGENT_ACTIVITIES.schedules.label(scheduleCount) : null,
                  ].filter(Boolean).join(", ")}
                  onClick={() => handleSelectTab("background")}
                  className={tabClass(isSelected("background"))}
                >
                  <ActivityTabCount activity="shells" count={shellCount} />
                  <ActivityTabCount activity="schedules" count={scheduleCount} />
                </button>
              )}
              {hasDescendantsTab && (
                <button
                  type="button"
                  role="tab"
                  data-testid="dock-tab-descendants"
                  aria-selected={isSelected("descendants")}
                  aria-label={AGENT_ACTIVITIES.descendants.label(activeDescendantCount)}
                  onClick={() => handleSelectTab("descendants")}
                  className={tabClass(isSelected("descendants"))}
                >
                  <ActivityTabCount activity="descendants" count={activeDescendantCount} />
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
