"use client";

import { isHostQuote, type ChatQuote, type Quote } from "@/lib/contracts/types";

import { useSeenPosition } from "@/lib/context/use-seen-position";
import { useUserMessages, withUserMessages } from "@/lib/context/use-user-messages";
import { useTranslations } from "next-intl";
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import type { ComponentProps, ComponentType } from "react";

import type { AgentSidebar as AgentSidebarComponent } from "@/components/agent-sidebar";
import { ErrorBoundary } from "@/components/connection/error-boundary";
import { CodeHighlighterPreloader } from "@/components/content/code-highlighter-preloader";
import type { Composer as ComposerComponent, StageQueueBatch } from "@/components/conversation/composer";
import { PendingQuestions, QuestionPanel } from "@/components/conversation/pending-questions";
import { PendingStrip } from "@/components/conversation/pending-strip";
import { AgentStepsCard } from "@/components/conversation/steps/agent-steps";
import type { UploadButton as UploadButtonComponent } from "@/components/conversation/upload-button";
import { CurrentSharedContextPanel, type SharedContextPanel as ContextPanelComponent } from "@/components/context/shared-context-panel";
import { ContextPanelToggle } from "@/components/shell/context-panel-toggle";
import type { HeaderBar as HeaderBarComponent } from "@/components/shell/header-bar";
import { HomeLayout } from "@/components/shell/home-layout";
import { hasQuietTailReturn, hasSavedTimelinePlace, hasTailDeparture, timelineReadingKey, type ReloadRestoreConfig, type TimelineView as TimelineViewComponent } from "@/components/timeline";
import { InlineError } from "@/components/ui/inline-error";
import { useBrowser } from "@/lib/browser/browser-provider";
import { usePendingMessages, withoutTimelineDuplicates } from "@/lib/agents/use-pending-messages";
import { useAgentVisibility } from "@/lib/agents/use-agent-visibility";
import { isAgentRunning, type useAgents } from "@/lib/agents/use-agents";
import type { useSidebarCollapsed } from "@/lib/agents/sidebar";
import { useReplySuggestion } from "@/lib/composer/use-reply-suggestion";
import { useToUser } from "@/lib/context/use-to-user";
import { useWorkspaceFileHistory } from "@/lib/context/workspace-file-history";
import { useWorkspaceFileStore } from "@/lib/context/workspace-file-store";
import type { AgentRow, AgentUuid, ConversationAddress, DeliveredUploadStatus, LiveConversationLink, UserMessage } from "@/lib/contracts/types";
import { errMsg } from "@/lib/contracts/errors";
import { noteMessageReceipt } from "@/lib/format/interaction-timing";
import { cn } from "@/lib/format/utils";
import type { Harness } from "@/lib/harness/harness";
import type { AlertsSignal } from "@/lib/notifications/use-firing-alerts";
import { useMobileAttention } from "@/lib/notifications/use-mobile-attention";
import { useQuestions } from "@/lib/notifications/use-questions";
import type { useInspectorOpen } from "@/lib/inspector/inspector-panel-store";
import { FLEX, FLEX_1, FLEX_COL, MIN_H_0, MIN_W_0, OVERFLOW_HIDDEN } from "@/lib/layout/layout";
import type { useBreakpoint } from "@/lib/layout/breakpoint";
import { useStore, type InspectorActivitySection, type Store } from "@/lib/state/store";
import type { useUserSettings } from "@/lib/state/use-user-settings";
import { timelineMaxWidthCss } from "@/lib/timeline/timeline-width";
import type { UseTimelineResult } from "@/lib/timeline/timeline-view";
import { overlayHeight } from "@/lib/layout/bottom-overlay";
import { MessageDeliveryUnknownError } from "@/lib/transport/api";
import { type LiveContinuationView, type LiveRosterState, useApi, useFrozenChat, useStreamHub, useWallNow } from "@/lib/transport/transport-context";

// meiva:note
// The home route splits in two: `page.tsx` is the composition root that reads every hook and
// hands the values down, and this module is the surface that renders them. A test renders the
// surface with the values it wants and the children it wants to watch; nothing here reads a
// store, a router or a breakpoint on its own, so no test has to patch a module to steer it.
// meiva:link ui/web/src/docs/frontend-state/frontend-state.md

const COMPOSER_REST_HEIGHT_CSS =
  "calc(1px + 3.125rem + max(1.5rem, var(--safe-area-bottom, env(safe-area-inset-bottom, 0px))))";

type AgentSidebarSlot = ComponentType<ComponentProps<typeof AgentSidebarComponent>>;
type ContextPanelSlot = ComponentType<ComponentProps<typeof ContextPanelComponent>>;
type HeaderBarSlot = ComponentType<ComponentProps<typeof HeaderBarComponent>>;
type TimelineViewSlot = ComponentType<ComponentProps<typeof TimelineViewComponent>>;
type ComposerSlot = ComponentType<ComponentProps<typeof ComposerComponent>>;
type UploadButtonSlot = ComponentType<ComponentProps<typeof UploadButtonComponent>>;

type StoreView = Pick<Store, "focusComposer" | "composerFocusToken" | "setMobileSidebarOpen">;
type AgentsView = Pick<
  ReturnType<typeof useAgents>,
  | "agents"
  | "ancestors"
  | "nodes"
  | "activeAgent"
  | "pendingActions"
  | "pendingSpawnCount"
  | "spawn"
  | "fork"
  | "restart"
  | "compact"
  | "isLoading"
> & { activeId: number | null };
type BreakpointView = Pick<ReturnType<typeof useBreakpoint>, "isNarrow" | "isLarge">;
type SidebarView = ReturnType<typeof useSidebarCollapsed>;
type InspectorView = Pick<ReturnType<typeof useInspectorOpen>, "setOpen">;
type SettingsView = Pick<ReturnType<typeof useUserSettings>, "settings" | "isLoading">;
type TimelineViewState = Pick<
  UseTimelineResult,
  | "items"
  | "compactBuffer"
  | "streamingCode"
  | "turnActive"
  | "loadAround"
  | "hasMoreOlder"
  | "loadingOlder"
  | "readerLoadingOlder"
  | "loadOlder"
  | "isLoading"
  | "sourceReady"
  | "historyUnmigrated"
  | "frozenChatManifestSha256"
  | "error"
  | "isFetching"
  | "retryTimeline"
> & Partial<Pick<
  UseTimelineResult,
  "liveCompact" | "cancelBackgroundOlderLoad" | "sourceFresh" | "activeTurnStartedAt" | "serverClockOffsetMs"
>>;

// meiva:note
// Every field is one source's value, read once by the route: a hook's result narrowed to what the
// surface renders, a store selection, or one of the child components the surface draws. `bfcacheId`
// is the session-history entry the timeline keys its scroll memory on, and `alerts` is the
// firing-alert signal in the header badge -- both values, so the surface never looks either up.
// meiva:link ui/web/src/docs/frontend-state/frontend-state.md
export interface HomePageProps {
  showError: (msg: string) => void;
  store: StoreView;
  breakpoint: BreakpointView;
  sidebar: SidebarView;
  agents: AgentsView;
  switchingConversation: boolean;
  continuation?: LiveContinuationView;
  selectedAddress?: ConversationAddress | null;
  liveRoster?: LiveRosterState;
  liveAgents?: readonly LiveConversationLink[];
  inspector: InspectorView;
  settings: SettingsView;
  timeline: TimelineViewState;
  bfcacheId: string;
  alerts: AlertsSignal;
  contextPanel: { open: boolean; setOpen: (open: boolean) => void };
  AgentSidebar: AgentSidebarSlot;
  ContextPanel: ContextPanelSlot;
  HeaderBar: HeaderBarSlot;
  TimelineView: TimelineViewSlot;
  Composer: ComposerSlot;
  UploadButton: UploadButtonSlot;
}

const NO_UNREAD_REVEAL = { decided: true, itemId: null } as const;
const NO_PUBLICATIONS: readonly UserMessage[] = [];

export function HomePageView(props: HomePageProps) {
  const {
    agents,
    switchingConversation,
    continuation,
    selectedAddress,
    liveAgents,
    liveRoster,
    AgentSidebar,
    bfcacheId,
    breakpoint,
    Composer,
    contextPanel,
    ContextPanel,
    HeaderBar,
    inspector,
    settings,
    showError,
    sidebar,
    store,
    TimelineView,
    timeline,
    alerts,
    UploadButton,
  } = props;
  const { isNarrow, isLarge } = breakpoint;
  const {
    agents: roster,
    nodes,
    activeAgent,
    activeId,
    pendingActions,
    pendingSpawnCount,
    isLoading: agentsLoading,
  } = agents;
  const diagnostics = useStreamHub().transport.diagnostics;
  const toUser = useToUser(activeId);
  const setAgentVisibility = useAgentVisibility();
  const [mobileContextOpen, setMobileContextOpen] = useState(false);
  const session = useBrowser().session;
  const [currentChoices, setCurrentChoices] = useState<Record<string, string>>({});
  const [activityFocus, setActivityFocus] = useState<{ agent: AgentUuid; section: InspectorActivitySection } | null>(null);
  const current = continuation?.address === selectedAddress && continuation?.inspector ? continuation : undefined;
  const choiceKey = current && `meiva.live-chat.context:${current.agent}`;
  const storedChoice = choiceKey ? session.read(choiceKey) : undefined;
  const currentChoice = (choiceKey && currentChoices[choiceKey]) ??
    (storedChoice?.state === "found" ? storedChoice.value : "");
  const currentInspecting = currentChoice.endsWith(":inspector");
  const saveContextChoice = useCallback((key: string, inspecting: boolean) => {
    const choice = inspecting ? "context:inspector" : "context";
    session.write(key, choice);
    setCurrentChoices((previous) => ({ ...previous, [key]: choice }));
  }, [session]);
  const setCurrentChoice = useCallback((inspecting: boolean) => {
    if (choiceKey) saveContextChoice(choiceKey, inspecting);
  }, [choiceKey, saveContextChoice]);
  const sidebarEntryResetDone = useRef(false);

  // meiva:note
  // Entering the home surface releases a collapse that was loaded from the preference: the
  // first screen after a load is the conversation, and the reader who wants the rail closed
  // closes it again here. Only the loaded value is released -- a collapse made after mount is
  // the reader's own choice and the reset below does not run twice.
  useEffect(() => {
    if (sidebar.isLoading || sidebarEntryResetDone.current) return;
    sidebarEntryResetDone.current = true;
    if (sidebar.collapsed) sidebar.setCollapsed(false);
  }, [sidebar]);

  const contextAvailable = current !== undefined || activeId != null;
  const showContext = contextAvailable && (isLarge ? contextPanel.open : mobileContextOpen);
  const openContext = useCallback(() => {
    if (isLarge) contextPanel.setOpen(true);
    else setMobileContextOpen(true);
  }, [isLarge, contextPanel]);
  const inspectLiveActivity = (agent: AgentUuid, section: InspectorActivitySection) => {
    const key = `meiva.live-chat.context:${agent}`;
    saveContextChoice(key, true);
    setActivityFocus({ agent, section });
    openContext();
  };
  const workspaceFile = current?.workspaceFile;
  const openedWorkspaceFiles = useRef(new WeakSet<NonNullable<typeof workspaceFile>>());
  useLayoutEffect(() => {
    if (workspaceFile === undefined || openedWorkspaceFiles.current.has(workspaceFile)) return;
    openedWorkspaceFiles.current.add(workspaceFile);
    // Exit Inspector before paint when a file is opened or restored from browser history.
    // eslint-disable-next-line react-hooks/set-state-in-effect
    if (currentInspecting) setCurrentChoice(false);
    openContext();
  }, [workspaceFile, currentInspecting, openContext, setCurrentChoice]);
  useWorkspaceFileHistory(activeId, (agentId) => {
    openContext();
    inspector.setOpen(false, agentId);
  });
  const viewerMaximized = useWorkspaceFileStore((s) => s.maximized);
  const maximizeContext = isLarge && showContext && viewerMaximized;
  const dismissContext = () => {
    const files = useWorkspaceFileStore.getState();
    if (files.activeFile?.agentId === activeId && useStore.getState().activeId === activeId) {
      files.closeFile();
    }
    if (isLarge) files.setMaximized(false);
    if (isLarge) {
      contextPanel.setOpen(false);
    } else {
      setMobileContextOpen(false);
    }
  };

  const spawn = agents.spawn;
  const focusComposer = store.focusComposer;
  const handleSpawn = useCallback(
    async ({
      machine,
      model,
      reasoning_effort,
      harness,
    }: {
      machine?: string;
      model?: string;
      reasoning_effort?: string;
      harness?: Harness;
    }) => {
      const newId = await spawn(machine, model, reasoning_effort, harness);
      if (newId !== null) focusComposer();
    },
    [spawn, focusComposer],
  );

  const sidebarColumn = (
    <ErrorBoundary diagnostics={diagnostics}>
      <AgentSidebar
        agents={roster}
        liveAgents={liveAgents}
        ancestors={agents.ancestors}
        isLoading={agentsLoading || liveRoster?.loading === true}
        pendingActions={pendingActions}
        pendingSpawnCount={pendingSpawnCount}
        onVisibility={setAgentVisibility}
        onSpawn={handleSpawn}
        onRestart={agents.restart}
        onFork={agents.fork}
        onCompact={agents.compact}
        onOpenInspector={openContext}
        onInspectLiveActivity={inspectLiveActivity}
      />
    </ErrorBoundary>
  );
  const publicationTarget = activeAgent?.agent_id === activeId
    ? activeAgent.agent_uuid ?? (nodes == null ? activeAgent.agent_id : null)
    : null;
  const mainColumn = (
    <HomeContent
        activeId={activeId}
        activeAgent={activeAgent}
        publicationTarget={publicationTarget}
        switchingConversation={switchingConversation}
        onUnhide={activeAgent?.display_to_user === false
          ? () => void setAgentVisibility(activeAgent.agent_id, true)
          : undefined}
        agentsLoading={agentsLoading}
        showError={showError}
        contextAvailable={contextAvailable}
        contextPanelOpen={showContext}
        openContextPanel={openContext}
        breakpoint={breakpoint}
        settings={settings}
        store={store}
        timeline={timeline}
        continuation={continuation}
        selectedAddress={selectedAddress}
        liveRoster={liveRoster}
        bfcacheId={bfcacheId}
        alerts={alerts}
        HeaderBar={HeaderBar}
        TimelineView={TimelineView}
        Composer={Composer}
        UploadButton={UploadButton}
        sidebar={sidebar}
      />
  );
  const currentMetadata = current?.inspector;
  const inspectorColumn = showContext && currentMetadata ? (
    <ErrorBoundary diagnostics={diagnostics} resetKey={current.agent}>
      <CurrentSharedContextPanel
        metadata={currentMetadata}
        conversation={current}
        mobile={!isLarge}
        onClose={dismissContext}
        onOpenSidebar={maximizeContext && sidebar.collapsed ? () => sidebar.setCollapsed(false) : undefined}
        inspecting={currentInspecting}
        focusSection={activityFocus?.agent === current.agent ? activityFocus.section : undefined}
        onSectionFocused={() => setActivityFocus(null)}
        onDocument={() => setCurrentChoice(false)}
        onInspect={() => setCurrentChoice(!currentInspecting)}
      />
    </ErrorBoundary>
  ) : showContext && activeId !== null ? (
      <ErrorBoundary diagnostics={diagnostics} resetKey={activeId}>
        <ContextPanel
          agentId={activeId}
          document={toUser}
          mobile={!isLarge}
          onClose={dismissContext}
          onCollapse={isLarge ? dismissContext : undefined}
          // meiva:note
          // Filling the page hides the conversation and its header bar, where a collapsed sidebar
          // reopens: the panel's own bar carries that control then.
          onOpenSidebar={isLarge && viewerMaximized && sidebar.collapsed ? () => sidebar.setCollapsed(false) : undefined}
        />
      </ErrorBoundary>
    ) : null;

  // meiva:note
  // Both wrapper layers carry FLEX explicitly: the outer one as `flex flex-col` and the inner one as `flex` (HomeLayout's narrow branch is a fragment whose children are flex items of it). A wrapper built from FLEX_COL alone is display:block and the chain collapses to content height -- measured 2026-10-17 at 320/390/768: the timeline surface grew to 4920px inside a 664px viewport, I6 failed, and the composer was pushed off screen.
  // meiva:link ui/web/src/app/docs/layout-chain.md
  return (
    <main data-viewport-shell="" id="main-content" className={cn(FLEX, FLEX_1, MIN_H_0)}>
      <CodeHighlighterPreloader />
      <div className={cn(FLEX, FLEX_COL, FLEX_1, MIN_H_0, MIN_W_0)}>
        <div className={cn(FLEX, FLEX_1, MIN_H_0, MIN_W_0)}>
          <HomeLayout
            isNarrow={isNarrow}
            isLarge={isLarge}
            sidebarCollapsed={sidebar.collapsed}
            sidebar={sidebarColumn}
            main={maximizeContext ? inspectorColumn : mainColumn}
            inspector={maximizeContext ? null : inspectorColumn}
          />
        </div>
      </div>
    </main>
  );
}

interface HomeContentProps {
  activeId: number | null;
  activeAgent: AgentRow | undefined;
  publicationTarget: number | string | null;
  switchingConversation: boolean;
  onUnhide?: () => void;
  agentsLoading: boolean;
  showError: (msg: string) => void;
  contextAvailable: boolean;
  contextPanelOpen: boolean;
  openContextPanel: () => void;
  breakpoint: BreakpointView;
  settings: SettingsView;
  store: StoreView;
  timeline: TimelineViewState;
  continuation?: LiveContinuationView;
  selectedAddress?: ConversationAddress | null;
  liveRoster?: LiveRosterState;
  bfcacheId: string;
  alerts: AlertsSignal;
  HeaderBar: HeaderBarSlot;
  TimelineView: TimelineViewSlot;
  Composer: ComposerSlot;
  UploadButton: UploadButtonSlot;
  sidebar: SidebarView;
}

// meiva:link ui/web/src/docs/frontend-state/frontend-state.md
function HomeContent({
  activeId,
  activeAgent,
  publicationTarget,
  switchingConversation,
  onUnhide,
  agentsLoading,
  showError,
  contextAvailable,
  contextPanelOpen,
  openContextPanel,
  breakpoint,
  settings,
  store,
  timeline,
  continuation,
  selectedAddress = activeId,
  liveRoster,
  bfcacheId,
  alerts,
  HeaderBar,
  TimelineView,
  Composer,
  UploadButton,
  sidebar,
}: HomeContentProps) {
  const browser = useBrowser();
  const client = useApi();
  const frozenChat = useFrozenChat();
  const wallNow = useWallNow();
  const diagnostics = useStreamHub().transport.diagnostics;
  const t = useTranslations("common");
  const timelineText = useTranslations("timeline");
  const { isNarrow, isLarge } = breakpoint;
  const { settings: userSettings, isLoading: userSettingsLoading } = settings;
  const contentColumnMaxWidth = isNarrow
    ? undefined
    : timelineMaxWidthCss(userSettings["display.timeline_width_px"]);
  const composerMaxWidth = isNarrow
    ? undefined
    : timelineMaxWidthCss(userSettings["display.timeline_width_px"]);

  const resumed = frozenChat && !switchingConversation && continuation?.address === selectedAddress
    ? continuation : undefined;
  const archiveKey = timelineReadingKey(activeId, frozenChat, timeline.sourceReady, timeline.frozenChatManifestSha256);
  const threadKey = archiveKey ?? (resumed ? `node:${resumed.agent}:${resumed.generation}` : undefined);
  const scrollMemoryKey = threadKey === undefined ? undefined : `${bfcacheId}:agent:${threadKey}`;
  const reloadReadingRestoreEnabled = userSettings["feature.reloadReadingRestore"] !== false;
  const reloadRestore = useMemo<ReloadRestoreConfig>(() => {
    if (userSettingsLoading) return { state: "loading" };
    if (!reloadReadingRestoreEnabled) return { state: "disabled" };
    return { state: "enabled", session: browser.session, now: wallNow };
  }, [browser.session, reloadReadingRestoreEnabled, userSettingsLoading, wallNow]);
  const [quoteSelection, setQuoteSelection] = useState<{ quote: ChatQuote; revision: number } | null>(null);
  const [sendScrollSignal, setSendScrollSignal] = useState(0);
  const acceptQuote = useCallback((quote: ChatQuote) => setQuoteSelection((previous) => ({ quote, revision: (previous?.revision ?? 0) + 1 })), []);

  const stageSeqRef = useRef(0);
  const [stageQueue, setStageQueue] = useState<StageQueueBatch | null>(null);
  const [deliveringBatch, setDeliveringBatch] = useState<DeliveredUploadStatus | null>(null);
  const [uploadError, setUploadError] = useState<string | null>(null);
  const [inFlightSends, setInFlightSends] = useState<ReadonlyMap<number, string>>(new Map());

  const uploadHandler = useCallback(
    (files: File[]): Promise<void> => {
      if ((activeId == null && !resumed?.attachmentUploads) || files.length === 0) return Promise.resolve();
      setUploadError(null);
      stageSeqRef.current += 1;
      setStageQueue({ seq: stageSeqRef.current, files });
      return Promise.resolve();
    },
    [activeId, resumed?.attachmentUploads],
  );

  const {
    items,
    compactBuffer,
    streamingCode,
    turnActive,
    hasMoreOlder,
    loadingOlder,
    readerLoadingOlder,
    loadOlder,
    cancelBackgroundOlderLoad,
    isLoading,
    sourceReady,
    error: timelineError,
    isFetching,
    retryTimeline,
  } = timeline;
  const { messages: legacyPendingMessages, refreshAfterSend } = usePendingMessages(frozenChat ? null : activeId, showError);
  const pendingMessages = resumed?.pendingMessages ?? legacyPendingMessages;
  const liveItemsForDedup = resumed?.items ?? items;
  const inFlightSend = activeId == null ? undefined : inFlightSends.get(activeId);
  const visiblePendingMessages = useMemo(
    () => withoutTimelineDuplicates(pendingMessages, liveItemsForDedup)
      .filter((message) => inFlightSend === undefined || message.browser_send_id !== inFlightSend),
    [pendingMessages, liveItemsForDedup, inFlightSend],
  );
  const activeAgentRunning = isAgentRunning(activeAgent);
  const agentReportsRunning = activeAgent?.status === "running";
  const agentBusy = agentReportsRunning;

  const handleSend = useCallback(
    async (
      content: string,
      _fileIds: string[],
      clientMessageId: string,
      quote?: Quote,
    ): Promise<boolean> => {
      if (activeId == null) return false;
      const submitMs = wallNow();
      setInFlightSends((current) => new Map(current).set(activeId, clientMessageId));
      try {
        const receipt = await client.sendMessage(activeId, content, clientMessageId, quote);
        const id = receipt.inbound_id;
        const recovered = Boolean(receipt.duplicate || receipt.reconciled);
        if (id != null) noteMessageReceipt(submitMs, wallNow(), recovered);
        refreshAfterSend(id != null && !recovered
          ? { id, content, quote, browser_send_id: clientMessageId }
          : undefined);
        retryTimeline();
        return true;
      } catch (e: unknown) {
        if (e instanceof MessageDeliveryUnknownError) {
          showError(t("deliveryUnconfirmedToast"));
          throw e;
        }
        showError(`Send failed: ${errMsg(e)}`);
        return false;
      } finally {
        setInFlightSends((current) => {
          const next = new Map(current);
          if (next.get(activeId) === clientMessageId) next.delete(activeId);
          return next;
        });
      }
    },
    [activeId, client, refreshAfterSend, retryTimeline, showError, t, wallNow],
  );

  const handleUploadError = useCallback(
    (msg: string) => {
      setUploadError(msg);
      showError(`Upload failed: ${msg}`);
    },
    [showError],
  );

  const handleStop = useCallback(async () => {
    if (activeId == null) return;
    try {
      await client.interrupt(activeId);
    } catch (e: unknown) {
      showError(`Stop failed: ${errMsg(e)}`);
    }
  }, [activeId, client, showError]);

  // meiva:note
  // The bar names the agent in every mode, Inspector included: the mode changes what the
  // right column shows, not which conversation the reader is in, and a title reading
  // "Inspector" made the agent it still belonged to disappear (user 2026-10-21). The mode
  // stays visible in its own pressed toggle and in the column itself.
  // meiva:link ui/web/src/docs/frontend-components/home-shell-chrome/home-shell-chrome.md
  const activeLabel = activeAgent
    ? `Agent #${activeAgent.agent_id}${activeAgent.label ? ` \u00b7 ${activeAgent.label}` : ""}`
    : resumed?.label ?? (selectedAddress !== null ? String(selectedAddress) : "\u2026");
  const timelineWorking = frozenChat ? resumed?.hasActiveWork === true : turnActive && activeAgentRunning;
  const composerMode: "disabled" | "idle" | "busy" = frozenChat
    ? resumed?.canStop ? "busy" : resumed?.canSend ? "idle" : "disabled"
    : activeId == null ? "disabled" : agentBusy ? "busy" : "idle";
  const readablePublicationTarget = frozenChat ? null : publicationTarget;
  const publications = useUserMessages(activeId, readablePublicationTarget);
  const questions = useQuestions(frozenChat ? null : activeId);
  const pendingQuestions = questions.awaiting;
  const showMobileAttention = !frozenChat && breakpoint.isNarrow;
  const mobileAttention = useMobileAttention(showMobileAttention);
  const liveItems = resumed?.items;
  const displayedItems = useMemo(() => {
    const archive = withUserMessages(items, publications.data?.items ?? []);
    return liveItems?.length ? [...archive, ...liveItems] : archive;
  }, [items, liveItems, publications.data]);
  const pageOlder: TimelineViewState["loadOlder"] = resumed?.hasMoreOlder
    ? (origin) => resumed.loadOlder(origin === "reader") : loadOlder;
  const loadOlderForReveal = useCallback(() => loadOlder("background"), [loadOlder]);
  // meiva:note
  // A first visit or a warm tail return whose live timeline is already ready and unchanged past
  // its departure watermark (with no cached unseen delivery) can show its tail immediately instead
  // of hiding behind the loading ring for the /user-messages round-trip. Unqualified or changed
  // tail returns still wait for the entry seen feed so unread boundaries stay intact.
  // meiva:link ui/web/src/docs/frontend-components/timeline-view/sticky-scroll.md
  const openedState = () => {
    const tailReturn = hasTailDeparture(scrollMemoryKey, threadKey);
    const pub = publications.data;
    const hasCachedUnseen =
      pub?.items.some((message) => message.content !== null && message.id > pub.seen_id) ?? false;
    const quietTailReturn =
      tailReturn &&
      sourceReady &&
      !isLoading &&
      timeline.sourceFresh !== false &&
      !hasCachedUnseen &&
      hasQuietTailReturn(scrollMemoryKey, threadKey, displayedItems, compactBuffer);
    return {
      agentId: activeId,
      threadKey,
      rosterRow: activeAgent !== undefined,
      shown: false,
      quiet: activeAgent?.has_unread_user_messages === false && (!tailReturn || quietTailReturn),
      savedPlace: hasSavedTimelinePlace(scrollMemoryKey, threadKey, reloadRestore),
    };
  };
  const [opened, setOpened] = useState(openedState);
  if (opened.agentId !== activeId || opened.threadKey !== threadKey) setOpened(openedState());
  else if (!opened.rosterRow && activeAgent !== undefined) setOpened({ ...openedState(), shown: opened.shown });
  const onOpeningShown = useCallback(() => {
    setOpened((current) => current.agentId === activeId && current.threadKey === threadKey && !current.shown
      ? { ...current, shown: true }
      : current);
  }, [activeId, threadKey]);
  const openedQuiet = opened.agentId === activeId && opened.quiet;
  const seenReveal = useSeenPosition({
    agentId: activeId,
    publicationTarget: readablePublicationTarget,
    feed: {
      seenId: publications.data?.seen_id,
      messages: publications.data?.items ?? NO_PUBLICATIONS,
      updatedAt: publications.dataUpdatedAt,
      failed: publications.isError && !publications.isFetching,
    },
    items: displayedItems,
    timelineLoading: isLoading,
    hasMoreOlder,
    loadingOlder,
    loadOlder: loadOlderForReveal,
    revealWanted: !opened.savedPlace && !openedQuiet,
    openingShown: opened.agentId === activeId && opened.shown,
  });
  const replySuggestion = useReplySuggestion({
    agentId: activeId,
    status: activeAgent?.status,
    busy: agentBusy || turnActive,
    items: displayedItems,
    enabled: !userSettingsLoading && userSettings["behavior.replySuggestions"] === true,
  });

  const hasSteps = (resumed?.steps?.steps.length ?? 0) > 0;
  const dockSlotRef = useRef<HTMLDivElement>(null);
  const bottomDockRef = useRef<HTMLDivElement>(null);
  const [bottomOverlayHeight, setBottomOverlayHeight] = useState(0);
  const measureBottomOverlayHeight = useCallback(() => {
    const slot = dockSlotRef.current;
    const dock = bottomDockRef.current;
    return slot && dock ? overlayHeight(dock, slot) : 0;
  }, []);
  useLayoutEffect(() => {
    const slot = dockSlotRef.current;
    const dock = bottomDockRef.current;
    if (!slot || !dock) return;
    const sync = () => {
      const next = measureBottomOverlayHeight();
      setBottomOverlayHeight((prev) => (prev === next ? prev : next));
    };
    sync();
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(sync);
    observer.observe(slot);
    observer.observe(dock);
    return () => observer.disconnect();
  }, [measureBottomOverlayHeight]);

  return (
    <section className={cn("relative", FLEX, MIN_H_0, FLEX_1, MIN_W_0, OVERFLOW_HIDDEN)}>
      <ErrorBoundary diagnostics={diagnostics}>
        <div data-testid="timeline-surface" className={cn("relative", FLEX, FLEX_COL, FLEX_1, MIN_H_0, MIN_W_0)}>
          {timelineError && (!sourceReady || items.length === 0) && (
            <div className="mx-4 mt-14 mb-2">
              <InlineError
                onRetry={retryTimeline}
                retryLabel={timelineText("retryLoad")}
                retryDisabled={isFetching}
                detail={errMsg(timelineError)}
              >
                {timelineText("loadFailed")}
              </InlineError>
            </div>
          )}
          {timeline.historyUnmigrated && !resumed && (
            <p role="status" className="pointer-events-none absolute inset-0 z-10 grid place-content-center px-6 text-center text-sm text-muted-foreground">
              {timelineText("historyUnmigrated")}
            </p>
          )}
          {frozenChat && liveRoster?.failure && (
            <InlineError className="px-4 pt-2" onRetry={liveRoster.failure.retry}
              retryDisabled={liveRoster.failure.retrying} retryLabel={t("retry")}>
              {t("liveRosterUnavailable")}
            </InlineError>
          )}
          {frozenChat && !liveRoster?.failure && selectedAddress !== null && !liveRoster?.loading && !resumed && activeId === null && (
            <p role="status" className="px-4 pt-2 text-sm text-muted-foreground">{t("liveConversationUnavailable")}</p>
          )}
          <TimelineView
            key={threadKey ?? "unselected"}
            items={displayedItems}
            compactBuffer={compactBuffer}
            liveCompact={timeline.liveCompact}
            threadKey={threadKey}
            scrollMemoryKey={scrollMemoryKey}
            reloadRestore={reloadRestore}
            streamingCode={streamingCode}
            turnActive={timelineWorking}
            activeTurnStartedAt={frozenChat ? resumed?.activeTurnStartedAt : timeline.activeTurnStartedAt}
            serverClockOffsetMs={frozenChat ? resumed?.serverClockOffsetMs : timeline.serverClockOffsetMs}
            hasMoreOlder={hasMoreOlder || resumed?.hasMoreOlder}
            loadingOlder={loadingOlder || (resumed?.hasMoreOlder && resumed.loadingOlder)}
            readerLoadingOlder={readerLoadingOlder || resumed?.readerLoadingOlder}
            scrollToBottomSignal={sendScrollSignal}
            onLoadOlder={pageOlder}
            onLoadAround={timeline.loadAround}
            onCancelBackgroundLoadOlder={cancelBackgroundOlderLoad}
            loading={(isLoading && !resumed?.available) || resumed?.loading === true || ((agentsLoading || liveRoster?.loading === true) && selectedAddress === null)}
            maxWidthCss={contentColumnMaxWidth}
            onOpeningShown={onOpeningShown}
            onReadingTail={resumed?.onReadingTail}
            reveal={openedQuiet || liveItems?.length ? NO_UNREAD_REVEAL : seenReveal}
            quoteAgent={resumed?.agent}
            onQuote={resumed?.available || !frozenChat ? acceptQuote : undefined}
            bottomOverlayHeight={bottomOverlayHeight}
          />
          <HeaderBar
            label={activeLabel}
            onUnhide={resumed?.unhide ?? onUnhide}
            onOpenSidebar={() => store.setMobileSidebarOpen(true)}
            sidebarCollapsed={sidebar.collapsed}
            alerts={alerts}
            mobileAttentionCount={showMobileAttention ? mobileAttention.count : undefined}
            mobileAttentionState={showMobileAttention ? mobileAttention.state : undefined}
            onToggleSidebar={() => {
              if (isNarrow) store.setMobileSidebarOpen(true);
              else sidebar.setCollapsed(!sidebar.collapsed);
            }}
            maxWidthCss={contentColumnMaxWidth}
            pinnedRight={
              isLarge && contextAvailable && !contextPanelOpen ? (
                <ContextPanelToggle open={false} onToggle={openContextPanel} />
              ) : null
            }
          >
            {!isLarge && contextAvailable && <ContextPanelToggle open={false} onToggle={openContextPanel} />}
          </HeaderBar>
          {resumed && hasSteps && (
            // meiva:note
            // Steps take their own row in the column between the timeline and the dock, so the
            // timeline viewport ends above them and no row scrolls underneath. The bottom margin
            // is the dock's overhang (pending strip, questions), which floats up from the
            // composer and would otherwise cover the steps; the order top to bottom is
            // timeline, steps, pending, composer.
            <div
              data-testid="agent-steps-slot"
              className="relative z-20 shrink-0 bg-background"
              style={{ marginBottom: bottomOverlayHeight }}
            >
              <AgentStepsCard
                key={`steps:${resumed.agent}:${resumed.generation}`}
                snapshot={resumed.steps}
                maxWidthCss={composerMaxWidth}
              />
            </div>
          )}
          <div
            ref={dockSlotRef}
            data-testid="composer-dock-slot"
            inert={switchingConversation}
            className="relative z-20 shrink-0 bg-background"
            style={{ height: COMPOSER_REST_HEIGHT_CSS }}
          >
            <div
              ref={bottomDockRef}
              data-testid="composer-bottom-dock"
              className="pointer-events-none absolute inset-x-0 bottom-0"
            >
              <PendingStrip
                items={visiblePendingMessages}
                host={resumed}
                deliveringBatch={deliveringBatch}
                maxWidthCss={composerMaxWidth}
              />
              {activeAgent?.harness === "meiva" && activeAgent.supports_vision === null && (
                <p
                  role="status"
                  style={composerMaxWidth ? { maxWidth: composerMaxWidth } : undefined}
                  className="pointer-events-auto mx-auto w-full bg-background px-3 py-2 text-sm text-muted-foreground"
                >
                  {t("modelCapabilitiesUnavailable")}
                </p>
              )}
              <div className="relative">
                {resumed?.status}
                {resumed?.answerQuestions && resumed.replaceQuestions && resumed.refreshQuestions && (
                  <QuestionPanel
                    key={`${resumed.agent}:${resumed.generation}`}
                    agentId={`${resumed.agent}:${resumed.generation}`}
                    questions={resumed.pendingQuestions ?? []} failed={resumed.questionsFailed === true}
                    maxWidthCss={composerMaxWidth} answer={resumed.answerQuestions}
                    onSettled={resumed.refreshQuestions} onChanged={resumed.replaceQuestions}
                    answerable={resumed.canSend}
                  />
                )}
                {!frozenChat && activeId !== null && <PendingQuestions key={activeId} agentId={activeId} questions={pendingQuestions} failed={questions.error} maxWidthCss={composerMaxWidth} />}
                <Composer
                  key={resumed ? `${resumed.agent}:${resumed.generation}` : undefined}
                  draftAddress={activeId === null ? resumed?.agent : undefined}
                  diagnostics={diagnostics}
                  quoteAddress={resumed?.agent}
                  quoteSelection={quoteSelection}
                  supportsRichDelivery={resumed === undefined}
                  hostUploads={resumed?.attachmentUploads}
                  hostCommands={resumed?.hostCommands}
                  canSend={resumed?.canSend}
                  maxWidthCss={composerMaxWidth}
                  mode={composerMode}
                  emptyConversation={(resumed?.available === true || (activeId !== null && sourceReady && !timeline.historyUnmigrated && !timelineError)) &&
                    !timelineWorking && !hasMoreOlder && displayedItems.length === 0 &&
                    visiblePendingMessages.length === 0 && pendingQuestions.length === 0 && !resumed?.pendingQuestions?.length}
                  onSend={(content, files, key, quote) => {
                    setSendScrollSignal((count) => count + 1);
                    return resumed
                      ? resumed.submit(content, files, key, quote)
                      : handleSend(content, files, key, quote && !isHostQuote(quote) ? quote : undefined);
                  }}
                  onStop={resumed?.stop ?? handleStop}
                  stageQueue={stageQueue}
                  onDeliveringBatchChange={setDeliveringBatch}
                  onUploadError={handleUploadError}
                  focusToken={store.composerFocusToken}
                  agentId={activeId}
                  suggestions={resumed ? (resumed.suggestions ?? replySuggestion?.suggestions) : replySuggestion?.suggestions}
                  suggestionOfferId={resumed ? undefined : replySuggestion?.offer_id}
                >
                  {(!frozenChat || resumed?.attachmentUploads) && <UploadButton
                    agentId={frozenChat ? null : activeId}
                    enabled={frozenChat ? resumed?.canSend : undefined}
                    onUpload={uploadHandler}
                    uploading={false}
                    progress={0}
                    count={0}
                    error={uploadError}
                  />}
                </Composer>
              </div>
            </div>
          </div>
        </div>
      </ErrorBoundary>
    </section>
  );
}
