"use client";

import type { Quote } from "@/lib/contracts/types";

import { useSeenPosition } from "@/lib/context/use-seen-position";
import { useUserMessages, withUserMessages } from "@/lib/context/use-user-messages";
import { useTranslations } from "next-intl";
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import type { ComponentProps, ComponentType } from "react";

import type { AgentSidebar as AgentSidebarComponent } from "@/components/agent-sidebar";
import { ErrorBoundary } from "@/components/connection/error-boundary";
import { CodeHighlighterPreloader } from "@/components/content/code-highlighter-preloader";
import { clearPersistedSend, type Composer as ComposerComponent, type StageQueueBatch } from "@/components/conversation/composer";
import { PendingQuestions } from "@/components/conversation/pending-questions";
import { PendingStrip } from "@/components/conversation/pending-strip";
import type { UploadButton as UploadButtonComponent } from "@/components/conversation/upload-button";
import type { SharedContextPanel as ContextPanelComponent } from "@/components/context/shared-context-panel";
import { ContextPanelToggle } from "@/components/shell/context-panel-toggle";
import type { HeaderBar as HeaderBarComponent } from "@/components/shell/header-bar";
import { HomeLayout } from "@/components/shell/home-layout";
import { hasSavedTimelinePlace, hasTailDeparture, type ReloadRestoreConfig, type TimelineView as TimelineViewComponent } from "@/components/timeline";
import { InlineError } from "@/components/ui/inline-error";
import { useBrowser } from "@/lib/browser/browser-provider";
import { usePendingMessagesState, withoutTimelineDuplicates } from "@/lib/agents/use-pending-messages";
import { useAgentVisibility } from "@/lib/agents/use-agent-visibility";
import type { useAgents } from "@/lib/agents/use-agents";
import type { useSidebarCollapsed } from "@/lib/agents/sidebar";
import { useReplySuggestion } from "@/lib/composer/use-reply-suggestion";
import { useToUser } from "@/lib/context/use-to-user";
import { useWorkspaceFileHistory } from "@/lib/context/workspace-file-history";
import { useWorkspaceFileStore } from "@/lib/context/workspace-file-store";
import type { AgentRow, DeliveredUploadStatus, UserMessage } from "@/lib/contracts/types";
import { errMsg } from "@/lib/contracts/errors";
import { cn } from "@/lib/format/utils";
import { clearMessageSent, markMessageSent } from "@/lib/format/interaction-timing";
import type { Harness } from "@/lib/harness/harness";
import type { AlertsSignal } from "@/lib/notifications/use-firing-alerts";
import { useMobileAttention } from "@/lib/notifications/use-mobile-attention";
import { useQuestions } from "@/lib/notifications/use-questions";
import type { useInspectorOpen } from "@/lib/inspector/inspector-panel-store";
import { FLEX, FLEX_1, FLEX_COL, MIN_H_0, MIN_W_0, OVERFLOW_HIDDEN } from "@/lib/layout/layout";
import type { useBreakpoint } from "@/lib/layout/breakpoint";
import type { Store } from "@/lib/state/store";
import type { useUserSettings } from "@/lib/state/use-user-settings";
import { timelineMaxWidthCss } from "@/lib/timeline/timeline-width";
import type { UseTimelineResult } from "@/lib/timeline/use-timeline";
import { ApiError, MessageDeliveryUnknownError } from "@/lib/transport/api";
import { useApi, useStreamHub, useWallNow } from "@/lib/transport/transport-context";
import { LocalSendActions, projectLocalSends, reconcileLocalSends, useLocalSends, type LocalSendRequest } from "@/lib/composer/use-local-sends";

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
  | "activeAgent"
  | "activeId"
  | "pendingActions"
  | "pendingSpawnCount"
  | "spawn"
  | "fork"
  | "restart"
  | "compact"
  | "isLoading"
>;
type BreakpointView = Pick<ReturnType<typeof useBreakpoint>, "isNarrow" | "isLarge">;
type SidebarView = ReturnType<typeof useSidebarCollapsed>;
type InspectorView = Pick<ReturnType<typeof useInspectorOpen>, "open" | "toggle">;
type SettingsView = Pick<ReturnType<typeof useUserSettings>, "settings" | "isLoading">;
interface TimelineStoreView {
  // meiva:note
  // Page-clock time of the last event the selected thread received (0 = none). Fallback anchor
  // when a live work block or pending activity window has no timestamped items yet.
  // meiva:link ui/web/src/docs/frontend-components/timeline-view/deep-collapse.md
  liveAnchorAt: number;
}
type TimelineViewState = Pick<
  UseTimelineResult,
  | "items"
  | "compactBuffer"
  | "streamingCode"
  | "turnActive"
  | "runtimeCoordinates"
  | "loadAround"
  | "awaitingPickup"
  | "hasMoreOlder"
  | "loadingOlder"
  | "readerLoadingOlder"
  | "loadOlder"
  | "isLoading"
  | "sourceReady"
  | "retainedItemsMax"
  | "error"
  | "isFetching"
  | "retryTimeline"
> & Partial<Pick<UseTimelineResult, "liveCompact" | "cancelBackgroundOlderLoad" | "settlingIdle" | "snapshotRevision" | "readSnapshotRevision">>;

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
  inspector: InspectorView;
  settings: SettingsView;
  timeline: TimelineViewState;
  timelineStore: TimelineStoreView;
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
    timelineStore,
    alerts,
    UploadButton,
  } = props;
  const { isNarrow, isLarge } = breakpoint;
  const {
    agents: roster,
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

  // meiva:link ui/web/src/docs/frontend-state/shared-context/shared-context.md
  // meiva:note
  // The mode owns the panel: entering inspector while the shared-context column
  // is closed still shows it, because otherwise the mode would be on with
  // nothing to inspect. On mobile the inspector keeps its own sheet.
  // meiva:link ui/web/src/docs/frontend-state/shared-context/shared-context.md
  useWorkspaceFileHistory(activeId);
  const activeWorkspaceFile = useWorkspaceFileStore((s) => s.activeFile);
  // meiva:note
  // The file viewer fills the page in place of the conversation (desktop only); the sidebar stays.
  const viewerMaximized = useWorkspaceFileStore((s) => s.maximized);
  const showContext = isLarge
    ? activeId != null && (contextPanel.open || inspector.open || activeWorkspaceFile != null)
    : mobileContextOpen || inspector.open || activeWorkspaceFile != null;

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
        ancestors={agents.ancestors}
        isLoading={agentsLoading}
        pendingActions={pendingActions}
        pendingSpawnCount={pendingSpawnCount}
        onVisibility={setAgentVisibility}
        onSpawn={handleSpawn}
        onRestart={agents.restart}
        onFork={agents.fork}
        onCompact={agents.compact}
      />
    </ErrorBoundary>
  );
  const mainColumn = (
    <HomeContent
        activeId={activeId}
        activeAgent={activeAgent}
        onUnhide={activeAgent?.display_to_user === false
          ? () => void setAgentVisibility(activeAgent.agent_id, true)
          : undefined}
        agentsLoading={agentsLoading}
        showError={showError}
        contextAvailable={!isLarge && activeId != null}
        openContext={() => { setMobileContextOpen(true); if (inspector.open) inspector.toggle(); }}
        contextPanelOpen={showContext}
        openContextPanel={() => contextPanel.setOpen(true)}
        breakpoint={breakpoint}
        settings={settings}
        store={store}
        timeline={timeline}
        timelineStore={timelineStore}
        bfcacheId={bfcacheId}
        alerts={alerts}
        HeaderBar={HeaderBar}
        TimelineView={TimelineView}
        Composer={Composer}
        UploadButton={UploadButton}
        sidebar={sidebar}
      />
  );
  const inspectorColumn =
    showContext && activeId != null ? (
      <ErrorBoundary diagnostics={diagnostics} resetKey={activeId}>
        <ContextPanel
          agentId={activeId}
          document={toUser}
          mobile={!isLarge}
          onClose={() => {
            useWorkspaceFileStore.getState().closeFile();
            setMobileContextOpen(false);
            if (inspector.open) inspector.toggle();
          }}
          onCollapse={
            isLarge
              ? () => {
                  useWorkspaceFileStore.getState().closeFile();
                  useWorkspaceFileStore.getState().setMaximized(false);
                  contextPanel.setOpen(false);
                  if (inspector.open) inspector.toggle();
                }
              : undefined
          }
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
            main={isLarge && viewerMaximized && inspectorColumn !== null ? inspectorColumn : mainColumn}
            inspector={isLarge && viewerMaximized && inspectorColumn !== null ? null : inspectorColumn}
          />
        </div>
      </div>
    </main>
  );
}

interface HomeContentProps {
  activeId: number | null;
  activeAgent: AgentRow | undefined;
  onUnhide?: () => void;
  agentsLoading: boolean;
  showError: (msg: string) => void;
  contextAvailable: boolean;
  openContext: () => void;
  contextPanelOpen: boolean;
  openContextPanel: () => void;
  breakpoint: BreakpointView;
  settings: SettingsView;
  store: StoreView;
  timeline: TimelineViewState;
  timelineStore: TimelineStoreView;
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
  onUnhide,
  agentsLoading,
  showError,
  contextAvailable,
  openContext,
  contextPanelOpen,
  openContextPanel,
  breakpoint,
  settings,
  store,
  timeline,
  timelineStore,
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

  const reloadReadingRestoreEnabled = userSettings["feature.reloadReadingRestore"] !== false;
  const reloadRestore = useMemo<ReloadRestoreConfig>(() => {
    if (userSettingsLoading) return { state: "loading" };
    if (!reloadReadingRestoreEnabled) return { state: "disabled" };
    return { state: "enabled", session: browser.session, now: wallNow };
  }, [browser.session, reloadReadingRestoreEnabled, userSettingsLoading, wallNow]);
  const [quoteSelection, setQuoteSelection] = useState<{ quote: Quote; revision: number } | null>(null);
  const acceptQuote = useCallback((quote: Quote) => setQuoteSelection((previous) => ({ quote, revision: (previous?.revision ?? 0) + 1 })), []);

  const stageSeqRef = useRef(0);
  const [stageQueue, setStageQueue] = useState<StageQueueBatch | null>(null);
  const [deliveringBatch, setDeliveringBatch] = useState<DeliveredUploadStatus | null>(null);
  const [uploadError, setUploadError] = useState<string | null>(null);

  const uploadHandler = useCallback(
    (files: File[]): Promise<void> => {
      if (activeId == null || files.length === 0) return Promise.resolve();
      setUploadError(null);
      stageSeqRef.current += 1;
      setStageQueue({ seq: stageSeqRef.current, files });
      return Promise.resolve();
    },
    [activeId],
  );

  const {
    items,
    compactBuffer,
    streamingCode,
    turnActive,
    awaitingPickup,
    settlingIdle = false,
    snapshotRevision = 0,
    readSnapshotRevision,
    hasMoreOlder,
    loadingOlder,
    readerLoadingOlder,
    loadOlder,
    cancelBackgroundOlderLoad,
    isLoading,
    sourceReady,
    retainedItemsMax,
    error: timelineError,
    isFetching,
    retryTimeline,
  } = timeline;
  const pendingState = usePendingMessagesState(activeId, showError);
  const pendingMessages = pendingState.items;
  const local = useLocalSends(activeId, browser.objectUrls);
  const { update: updateSend, start: startSend, retire: retireSends, dismiss: dismissLocalSend, markClockSettled, stopClock } = local;
  const readTimelineRev = useCallback(
    (id: number) => readSnapshotRevision?.(id) ?? (id === activeId ? snapshotRevision : 0),
    [readSnapshotRevision, activeId, snapshotRevision],
  );
  const readPendingRev = pendingState.readUpdateCount;
  const retrying = useRef(new Set<string>());
  const uploadWatches = useRef(new Set<AbortController>());
  useEffect(() => {
    const watches = uploadWatches.current;
    return () => {
      for (const watch of watches) watch.abort();
      watches.clear();
    };
  }, []);
  const agentBusy = turnActive || activeAgent?.status === "running";
  const sendText = useCallback(async (
    agentId: number,
    content: string,
    clientMessageId: string,
    quote?: Quote,
    reconcileFirst?: boolean,
  ): Promise<boolean> => {
    try {
      const receipt = await (reconcileFirst
        ? client.sendMessage(agentId, content, clientMessageId, quote, { reconcileFirst })
        : client.sendMessage(agentId, content, clientMessageId, quote));
      updateSend(clientMessageId, {
        state: "accepted",
        inboundId: receipt.inbound_id,
        timelineRev: readTimelineRev(agentId),
        pendingRev: readPendingRev(agentId),
      });
      return true;
    } catch (e: unknown) {
      if (e instanceof MessageDeliveryUnknownError) {
        updateSend(clientMessageId, { state: "unknown" });
        showError(t("deliveryUnconfirmedToast"));
      } else {
        updateSend(clientMessageId, { state: "failed" });
        showError(`Send failed: ${errMsg(e)}`);
      }
      return false;
    }
  }, [client, readPendingRev, readTimelineRev, showError, t, updateSend]);

  const handleSend = useCallback((content: string, _fileIds: string[], id: string, quote?: Quote) =>
    activeId === null ? Promise.resolve(false) : sendText(activeId, content, id, quote),
  [activeId, sendText]);

  const sendUpload = useCallback(async (request: LocalSendRequest, key: string) => {
    const { agentId, content, fileIds, quote, clientMessageId: id } = request;
    const controller = new AbortController();
    const stopped = () => controller.signal.aborted;
    uploadWatches.current.add(controller);
    try {
      const receipt = await client.submitUploadedFiles(agentId, fileIds, content, key, quote);
      if (stopped()) return false;
      updateSend(id, { state: "accepted" });
      void watchUpload(agentId, receipt.batch_id, id);
      return true;
    } catch (error) {
      uploadWatches.current.delete(controller);
      if (stopped()) return false;
      const permanentFailure = error instanceof ApiError && !error.retryable;
      updateSend(id, { state: permanentFailure ? "failed" : "unknown" });
      showError(`Upload failed: ${errMsg(error)}`);
      return false;
    }

    async function watchUpload(agentId: number, batchId: string, id: string) {
      try {
        while (!stopped()) {
          const status = await client.getUploadDeliveryStatus(agentId, batchId, controller.signal);
          if (stopped()) return;
          if (status.state !== "pending") {
            updateSend(id, status.state === "accepted"
              ? {
                  state: "accepted",
                  inboundId: status.inbound_id,
                  timelineRev: readTimelineRev(agentId),
                  pendingRev: readPendingRev(agentId),
                }
              : { state: "held" });
            return;
          }
          await new Promise<void>((resolve) => setTimeout(resolve, 350));
        }
      } catch {
        if (!stopped()) updateSend(id, { state: "unknown" });
      } finally {
        uploadWatches.current.delete(controller);
      }
    }
  }, [client, readPendingRev, readTimelineRev, showError, updateSend]);

  const handleLocalSend = useCallback((request: LocalSendRequest) => {
    const startsWork = !agentBusy && local.clock === undefined;
    startSend(request, startsWork);
    if (startsWork) markMessageSent(request.agentId, request.sentAt);
    const delivery = request.fileIds.length > 0
      ? sendUpload(request, request.clientMessageId)
      : sendText(request.agentId, request.content, request.clientMessageId, request.quote);
    return delivery.then((ok) => {
      if (!ok && startsWork) clearMessageSent(request.agentId, request.sentAt);
      return ok;
    });
  }, [startSend, agentBusy, local.clock, sendUpload, sendText]);

  const retrySend = useCallback((id: string) => {
    const send = local.sends.find((entry) => entry.request.clientMessageId === id);
    if (!send || retrying.current.has(id)) return;
    retrying.current.add(id);
    const { agentId, content, fileIds, quote } = send.request;
    const operationKey = send.delivery.state === "held" ? `${id}:${client.newOperationKey()}` : send.operationKey;
    const retriedAt = wallNow();
    const startsWork = !agentBusy && local.clock === undefined;
    updateSend(
      id,
      { state: "sending" },
      operationKey,
      retriedAt,
      startsWork ? { agentId, startedAt: retriedAt } : undefined,
    );
    if (startsWork) markMessageSent(agentId, retriedAt);
    const delivery = fileIds.length === 0
      ? sendText(agentId, content, id, quote, send.delivery.state === "unknown")
      : sendUpload({ ...send.request, sentAt: retriedAt }, operationKey);
    void delivery.then((ok) => {
      if (ok) {
        clearPersistedSend(browser.session, agentId, id, content, quote);
      } else if (startsWork) {
        clearMessageSent(agentId, retriedAt);
      }
    }).finally(() => retrying.current.delete(id));
  }, [agentBusy, browser.session, client, local.clock, local.sends, sendText, sendUpload, updateSend, wallNow]);
  const dismissSend = useCallback((id: string) => {
    const send = local.sends.find((entry) => entry.request.clientMessageId === id);
    if (send) {
      clearPersistedSend(browser.session, send.request.agentId, id, send.request.content, send.request.quote);
    }
    dismissLocalSend(id);
  }, [browser.session, dismissLocalSend, local.sends]);
  const localSendActions = useMemo(
    () => ({ retry: retrySend, dismiss: dismissSend }),
    [retrySend, dismissSend],
  );

  const clockId = local.clock?.id;
  const agentSends = useMemo(
    () => local.sends.filter((send) => send.request.agentId === activeId),
    [local.sends, activeId],
  );
  const idleAuthoritative =
    sourceReady && !isFetching && !pendingState.isFetching && !agentBusy && !awaitingPickup && !settlingIdle;
  const { staleAcceptedIds, clockSettled: localClockSettled } = useMemo(
    () => reconcileLocalSends({
      agentSends,
      clock: local.clock,
      items,
      pendingMessages,
      idleAuthoritative,
      snapshotRevision,
      pendingUpdateCount: pendingState.updateCount,
    }),
    [agentSends, local.clock, items, pendingMessages, idleAuthoritative, snapshotRevision, pendingState.updateCount],
  );
  const activeAgentSends = useMemo(
    () => (staleAcceptedIds.size === 0 ? agentSends : agentSends.filter((s) => !staleAcceptedIds.has(s.request.clientMessageId))),
    [agentSends, staleAcceptedIds],
  );
  const localClockDone = localClockSettled && !agentBusy && !awaitingPickup && !settlingIdle;
  const activeClockId = localClockDone ? undefined : clockId;
  const projection = useMemo(() => projectLocalSends(
    items, pendingMessages, activeAgentSends, activeClockId,
  ), [items, pendingMessages, activeAgentSends, activeClockId]);
  const visiblePendingMessages = useMemo(
    () => withoutTimelineDuplicates(projection.pending, items),
    [projection.pending, items],
  );
  const workingStartedAt = localClockDone ? undefined : local.clock?.startedAt;
  useEffect(() => {
    if (projection.canonical.size === 0 && staleAcceptedIds.size === 0) return;
    const toRetire = new Set([...projection.canonical, ...staleAcceptedIds]);
    retireSends(toRetire);
  }, [projection.canonical, staleAcceptedIds, retireSends]);
  useEffect(() => {
    if (clockId !== undefined && localClockSettled && !local.clock?.settled) {
      markClockSettled(clockId);
    }
  }, [clockId, localClockSettled, local.clock?.settled, markClockSettled]);
  useEffect(() => {
    if (localClockDone && clockId !== undefined) stopClock(clockId);
  }, [localClockDone, clockId, stopClock]);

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
    : "\u2026";
  const hasInFlightSend = activeAgentSends.some(
    (send) => !projection.canonical.has(send.request.clientMessageId) &&
      (send.delivery.state === "sending" || send.delivery.state === "accepted"),
  );
  const timelineWorking = timeline.runtimeCoordinates
    ? turnActive
    : workingStartedAt !== undefined || hasInFlightSend || (agentBusy && !awaitingPickup);
  const composerMode: "disabled" | "idle" | "busy" =
    activeId == null ? "disabled" : agentBusy ? "busy" : "idle";
  const publications = useUserMessages(activeId);
  const questions = useQuestions(activeId);
  const pendingQuestions = questions.awaiting;
  const mobileAttention = useMobileAttention(breakpoint.isNarrow);
  const displayedItems = useMemo(() => withUserMessages(items, publications.data?.items ?? []), [items, publications.data]);
  const renderedItems = projection.items === items
    ? displayedItems : withUserMessages(projection.items, publications.data?.items ?? []);
  const loadOlderForReveal = useCallback(() => loadOlder("background"), [loadOlder]);
  // meiva:note
  // A tail return waits for the entry feed even if the roster still shows the previous look's
  // unread state. A known-quiet first visit can show its tail as soon as the timeline is ready.
  // meiva:link ui/web/src/docs/frontend-components/timeline-view/sticky-scroll.md
  const openedState = () => {
    const contentKey = activeId == null ? undefined : String(activeId);
    const entryKey = `${bfcacheId}:agent:${activeId ?? "unselected"}`;
    return {
      agentId: activeId,
      rosterRow: activeAgent !== undefined,
      shown: false,
      quiet: activeAgent?.has_unread_user_messages === false && !hasTailDeparture(entryKey, contentKey),
      savedPlace: hasSavedTimelinePlace(entryKey, contentKey, reloadRestore),
    };
  };
  const [opened, setOpened] = useState(openedState);
  if (opened.agentId !== activeId) setOpened(openedState());
  else if (!opened.rosterRow && activeAgent !== undefined) setOpened({ ...openedState(), shown: opened.shown });
  const onOpeningShown = useCallback(() => {
    setOpened((current) => current.agentId === activeId && !current.shown ? { ...current, shown: true } : current);
  }, [activeId]);
  const seenReveal = useSeenPosition({
    agentId: activeId,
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
    revealWanted: !opened.savedPlace,
    openingShown: opened.agentId === activeId && opened.shown,
  });
  const replySuggestion = useReplySuggestion({
    agentId: activeId,
    status: activeAgent?.status,
    busy: agentBusy,
    items: displayedItems,
    enabled: !userSettingsLoading && userSettings["behavior.replySuggestions"] === true,
  });

  const dockSlotRef = useRef<HTMLDivElement>(null);
  const bottomDockRef = useRef<HTMLDivElement>(null);
  const [bottomOverlayHeight, setBottomOverlayHeight] = useState(0);
  const measureBottomOverlayHeight = useCallback(() => {
    const slot = dockSlotRef.current;
    const dock = bottomDockRef.current;
    return slot && dock ? Math.max(0, Math.ceil(dock.offsetHeight - slot.offsetHeight)) : 0;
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
          <LocalSendActions.Provider value={localSendActions}>
          <TimelineView
            key={activeId ?? "unselected"}
            items={renderedItems}
            localSendTarget={local.target?.agentId === activeId ? local.target : undefined}
            workingStartedAt={workingStartedAt}
            compactBuffer={compactBuffer}
            liveCompact={timeline.liveCompact}
            threadKey={activeId != null ? String(activeId) : undefined}
            scrollMemoryKey={`${bfcacheId}:agent:${activeId ?? "unselected"}`}
            reloadRestore={reloadRestore}
            streamingCode={streamingCode}
            turnActive={timelineWorking}
            lastEventAt={timelineStore.liveAnchorAt}
            hasMoreOlder={hasMoreOlder}
            loadingOlder={loadingOlder}
            readerLoadingOlder={readerLoadingOlder}
            onLoadOlder={loadOlder}
            onLoadAround={timeline.loadAround}
            runtimeCoordinates={timeline.runtimeCoordinates}
            onCancelBackgroundLoadOlder={cancelBackgroundOlderLoad}
            retainedItemsMax={retainedItemsMax}
            loading={isLoading || (agentsLoading && activeId === null)}
            maxWidthCss={contentColumnMaxWidth}
            onOpeningShown={onOpeningShown}
            reveal={opened.agentId === activeId && opened.quiet ? NO_UNREAD_REVEAL : seenReveal}
            onQuote={acceptQuote}
            bottomOverlayHeight={bottomOverlayHeight}
            measureBottomOverlayHeight={measureBottomOverlayHeight}
          />
          </LocalSendActions.Provider>
          <HeaderBar
            label={activeLabel}
            onUnhide={onUnhide}
            onOpenSidebar={() => store.setMobileSidebarOpen(true)}
            sidebarCollapsed={sidebar.collapsed}
            alerts={alerts}
            mobileAttentionCount={breakpoint.isNarrow ? mobileAttention.count : 0}
            mobileAttentionState={breakpoint.isNarrow ? mobileAttention.state : "ready"}
            onToggleSidebar={() => {
              if (isNarrow) store.setMobileSidebarOpen(true);
              else sidebar.setCollapsed(!sidebar.collapsed);
            }}
            maxWidthCss={contentColumnMaxWidth}
            pinnedRight={
              isLarge && activeId != null && !contextPanelOpen ? (
                <ContextPanelToggle open={false} onToggle={openContextPanel} />
              ) : null
            }
          >
            {contextAvailable && <ContextPanelToggle open={false} onToggle={openContext} />}
          </HeaderBar>
          <div
            ref={dockSlotRef}
            data-testid="composer-dock-slot"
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
                {activeId !== null && <PendingQuestions key={activeId} agentId={activeId} questions={pendingQuestions} failed={questions.error} maxWidthCss={composerMaxWidth} />}
                <Composer
                  diagnostics={diagnostics}
                  quoteSelection={quoteSelection}
                  maxWidthCss={composerMaxWidth}
                  mode={composerMode}
                  emptyConversation={activeId !== null && sourceReady && !timelineError &&
                    !timelineWorking && !hasMoreOlder && renderedItems.length === 0 &&
                    visiblePendingMessages.length === 0 && pendingQuestions.length === 0}
                  onSend={handleSend}
                  onLocalSend={handleLocalSend}
                  onStop={handleStop}
                  stageQueue={stageQueue}
                  onDeliveringBatchChange={setDeliveringBatch}
                  onUploadError={handleUploadError}
                  focusToken={store.composerFocusToken}
                  agentId={activeId}
                  suggestions={replySuggestion?.suggestions}
                  suggestionOfferId={replySuggestion?.offer_id}
                >
                  <UploadButton
                    agentId={activeId}
                    onUpload={uploadHandler}
                    uploading={false}
                    progress={0}
                    count={0}
                    error={uploadError}
                  />
                </Composer>
              </div>
            </div>
          </div>
        </div>
      </ErrorBoundary>
    </section>
  );
}
