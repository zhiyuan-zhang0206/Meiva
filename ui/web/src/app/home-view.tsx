"use client";

import type { ChatQuote } from "@/lib/contracts/types";

import { useCallback, useLayoutEffect, useMemo, useRef, useState } from "react";
import type { ComponentProps, ComponentType } from "react";
import { flushSync } from "react-dom";

import type { AgentSidebar as AgentSidebarComponent } from "@/components/agent-sidebar";
import { ErrorBoundary } from "@/components/connection/error-boundary";
import { CodeHighlighterPreloader } from "@/components/content/code-highlighter-preloader";
import type { Composer as ComposerComponent, ComposerHandle } from "@/components/conversation/composer";
import { UnifiedComposerDock } from "@/components/conversation/dock/unified-composer-dock";
import type { UploadButton as UploadButtonComponent } from "@/components/conversation/upload-button";
import { CurrentSharedContextPanel } from "@/components/context/shared-context-panel";
import type { NewAgentView as NewAgentViewComponent } from "@/components/new-agent";
import { ContextPanelToggle } from "@/components/shell/context-panel-toggle";
import type { HeaderBar as HeaderBarComponent } from "@/components/shell/header-bar";
import { HomeLayout } from "@/components/shell/home-layout";
import type { ReloadRestoreConfig, TimelineView as TimelineViewComponent } from "@/components/timeline";
import { InlineError } from "@/components/ui/inline-error";
import { useBrowser } from "@/lib/browser/browser-provider";
import { descendantTree } from "@/lib/agents/descendants";
import { useWorkspaceFileStore } from "@/lib/context/workspace-file-store";
import { fileQuoteLineParam, isAgentUuid, type AgentUuid, type ConversationAddress, type HostFileQuote, type LiveConversationLink } from "@/lib/contracts/types";
import { cn } from "@/lib/format/utils";
import { BAR_CLEAR_TOP_PADDING_CLASS, FLEX, FLEX_1, FLEX_COL, MIN_H_0, MIN_W_0, OVERFLOW_HIDDEN } from "@/lib/layout/layout";
import type { useBreakpoint } from "@/lib/layout/breakpoint";
import { useStagedUploads } from "@/lib/state/staged-uploads";
import type { ActivitySection, Store } from "@/lib/state/store";
import { timelineMaxWidthCss } from "@/lib/timeline/timeline-width";
import { overlayHeight } from "@/lib/layout/bottom-overlay";
import { type LiveContinuationView, type LiveRosterState, usePage, useWallNow } from "@/lib/transport/transport-context";
import { RETRY } from "@/lib/shared-copy";

// meiva:note
// The home route splits in two: `page.tsx` is the composition root that reads every hook and
// hands the values down, and this module is the surface that renders them. A test renders the
// surface with the values it wants and the children it wants to watch; nothing here reads a
// store, a router or a breakpoint on its own, so no test has to patch a module to steer it.
// meiva:link ui/web/src/docs/frontend-state/frontend-state.md

const COMPOSER_REST_HEIGHT_CSS =
  "calc(1px + 3.125rem + max(1.5rem, var(--safe-area-bottom, env(safe-area-inset-bottom, 0px))))";

type AgentSidebarSlot = ComponentType<ComponentProps<typeof AgentSidebarComponent>>;
type HeaderBarSlot = ComponentType<ComponentProps<typeof HeaderBarComponent>>;
type NewAgentViewSlot = ComponentType<ComponentProps<typeof NewAgentViewComponent>>;
type TimelineViewSlot = ComponentType<ComponentProps<typeof TimelineViewComponent>>;
type ComposerSlot = ComponentType<ComponentProps<typeof ComposerComponent>>;
type UploadButtonSlot = ComponentType<ComponentProps<typeof UploadButtonComponent>>;

type StoreView = Pick<Store, "focusComposer" | "composerFocusToken" | "setMobileSidebarOpen"> & {
  readonly selectAgent?: (agent: AgentUuid) => void;
  readonly creatingAgent?: boolean;
  readonly setActiveId?: Store["setActiveId"];
};
type BreakpointView = Pick<ReturnType<typeof useBreakpoint>, "isNarrow" | "isLarge">;

// The column width the conversation and the composer are held to on a wide screen.
const CONTENT_COLUMN_MAX_WIDTH_CSS = timelineMaxWidthCss(800);

// meiva:note
// Every field is one source's value, read once by the route: a hook's result narrowed to what the
// surface renders, a store selection, or one of the child components the surface draws. `bfcacheId`
// is the session-history entry the timeline keys its scroll memory on, a value, so the surface
// never looks it up.
// meiva:link ui/web/src/docs/frontend-state/frontend-state.md
export interface HomePageProps {
  store: StoreView;
  breakpoint: BreakpointView;
  continuation?: LiveContinuationView;
  selectedAddress: ConversationAddress | null;
  liveAgents?: readonly LiveConversationLink[];
  liveRoster?: LiveRosterState;
  bfcacheId: string;
  sidebar: { open: boolean; setOpen: (open: boolean) => void };
  contextPanel: { open: boolean; setOpen: (open: boolean) => void };
  AgentSidebar: AgentSidebarSlot;
  HeaderBar: HeaderBarSlot;
  NewAgentView?: NewAgentViewSlot;
  TimelineView: TimelineViewSlot;
  Composer: ComposerSlot;
  UploadButton: UploadButtonSlot;
}

const NO_ITEMS: NonNullable<LiveContinuationView["items"]> = [];
const NO_PENDING: NonNullable<LiveContinuationView["pendingMessages"]> = [];
const NO_LIVE_AGENTS: readonly LiveConversationLink[] = [];

export function HomePageView(props: HomePageProps) {
  const {
    continuation,
    selectedAddress,
    liveAgents,
    liveRoster,
    AgentSidebar,
    bfcacheId,
    breakpoint,
    Composer,
    contextPanel,
    HeaderBar,
    NewAgentView,
    sidebar,
    store,
    TimelineView,
    UploadButton,
  } = props;
  const creatingAgent = store.creatingAgent === true;
  const { isLarge, isNarrow } = breakpoint;
  const sidebarCollapsed = !isNarrow && !sidebar.open;
  const diagnostics = usePage().diagnostics;
  const [mobileContextOpen, setMobileContextOpen] = useState(false);
  // On a phone the Workbench covers the view it was opened over, so a change of view closes it.
  // A file restored with the new view opens it again in the layout effect below.
  const [contextAddress, setContextAddress] = useState(selectedAddress);
  if (contextAddress !== selectedAddress) {
    setContextAddress(selectedAddress);
    setMobileContextOpen(false);
  }
  const session = useBrowser().session;
  const [currentChoices, setCurrentChoices] = useState<Record<string, string>>({});
  const [activityFocus, setActivityFocus] = useState<{ agent: AgentUuid; section: ActivitySection } | null>(null);
  const [documentFocusToken, setDocumentFocusToken] = useState(0);
  const composerRef = useRef<ComposerHandle>(null);
  const acceptQuote = useCallback((quote: ChatQuote) => composerRef.current?.quote(quote), []);
  const current = continuation?.address === selectedAddress && continuation.inspector ? continuation : undefined;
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

  const contextAvailable = !creatingAgent && current !== undefined;
  const showContext = contextAvailable && (isLarge ? contextPanel.open : mobileContextOpen);
  const openContext = useCallback(() => {
    if (isLarge) contextPanel.setOpen(true);
    else setMobileContextOpen(true);
  }, [isLarge, contextPanel]);
  // Activity lives in the dock above the composer, so anything covering the conversation closes.
  const showLiveActivity = (agent: AgentUuid, section: ActivitySection) => {
    setActivityFocus({ agent, section });
    setMobileContextOpen(false);
    useWorkspaceFileStore.getState().setMaximized(false);
  };
  const clearActivityFocus = useCallback(() => setActivityFocus(null), []);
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
  const viewerMaximized = useWorkspaceFileStore((s) => s.maximized);
  const maximizeContext = isLarge && showContext && viewerMaximized;
  const dismissContext = () => {
    if (isLarge) {
      useWorkspaceFileStore.getState().setMaximized(false);
      contextPanel.setOpen(false);
    } else {
      setMobileContextOpen(false);
    }
  };
  const acceptContextQuote = useCallback((quote: ChatQuote) => {
    acceptQuote(quote);
    if (!isLarge) setMobileContextOpen(false);
  }, [acceptQuote, isLarge]);
  const openFileQuote = useCallback((quote: HostFileQuote) => {
    if (!current) return;
    if (quote.path === "to_user.md" && !quote.source_item_id && !quote.line_range) {
      current.openWorkspaceFile?.(undefined);
      setCurrentChoice(false);
      setDocumentFocusToken((token) => token + 1);
      openContext();
      return;
    }
    current.openWorkspaceFile?.(
      quote.path,
      fileQuoteLineParam(quote.line_range),
      quote.source_item_id ?? undefined,
      quote.via ?? undefined,
    );
    if (currentInspecting) setCurrentChoice(false);
    openContext();
  }, [current, currentInspecting, openContext, setCurrentChoice]);

  const sidebarColumn = (
    <ErrorBoundary diagnostics={diagnostics}>
      <AgentSidebar
        liveAgents={liveAgents}
        isLoading={liveRoster?.loading === true}
        onInspectLiveActivity={showLiveActivity}
        onCollapse={() => sidebar.setOpen(false)}
      />
    </ErrorBoundary>
  );
  const mainColumn = creatingAgent && NewAgentView ? (
    <ErrorBoundary diagnostics={diagnostics}>
      <NewAgentView
        HeaderBar={HeaderBar}
        onOpenSidebar={() => store.setMobileSidebarOpen(true)}
        sidebarCollapsed={sidebarCollapsed}
        onToggleSidebar={() => sidebar.setOpen(true)}
        onCreated={(created) => {
          store.setActiveId?.(isAgentUuid(created.agent) ? created.agent : created.alias);
        }}
      />
    </ErrorBoundary>
  ) : (
    <HomeContent
        contextAvailable={contextAvailable}
        contextPanelOpen={showContext}
        openContextPanel={openContext}
        sidebarCollapsed={sidebarCollapsed}
        openSidebar={() => sidebar.setOpen(true)}
        breakpoint={breakpoint}
        store={store}
        continuation={continuation}
        selectedAddress={selectedAddress}
        liveAgents={liveAgents}
        liveRoster={liveRoster}
        activityFocus={activityFocus}
        onShowActivity={showLiveActivity}
        onActivityShown={clearActivityFocus}
        composerRef={composerRef}
        onQuote={acceptQuote}
        onOpenFileQuote={current ? openFileQuote : undefined}
        bfcacheId={bfcacheId}
        HeaderBar={HeaderBar}
        TimelineView={TimelineView}
        Composer={Composer}
        UploadButton={UploadButton}
      />
  );
  const inspectorColumn = showContext && current.inspector ? (
    <ErrorBoundary diagnostics={diagnostics} resetKey={current.agent}>
      <CurrentSharedContextPanel
        metadata={current.inspector}
        conversation={current}
        mobile={!isLarge}
        onClose={dismissContext}
        onOpenSidebar={maximizeContext && sidebarCollapsed ? () => sidebar.setOpen(true) : undefined}
        inspecting={currentInspecting}
        onDocument={() => setCurrentChoice(false)}
        onInspect={() => setCurrentChoice(!currentInspecting)}
        onQuote={current.available ? acceptContextQuote : undefined}
        documentFocusToken={documentFocusToken}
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
            isNarrow={breakpoint.isNarrow}
            isLarge={isLarge}
            sidebarCollapsed={sidebarCollapsed}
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
  contextAvailable: boolean;
  contextPanelOpen: boolean;
  openContextPanel: () => void;
  sidebarCollapsed: boolean;
  openSidebar: () => void;
  breakpoint: BreakpointView;
  store: StoreView;
  continuation?: LiveContinuationView;
  selectedAddress: ConversationAddress | null;
  liveAgents?: readonly LiveConversationLink[];
  liveRoster?: LiveRosterState;
  activityFocus: { agent: AgentUuid; section: ActivitySection } | null;
  onShowActivity: (agent: AgentUuid, section: ActivitySection) => void;
  onActivityShown: () => void;
  composerRef: React.RefObject<ComposerHandle | null>;
  onQuote: (quote: ChatQuote) => void;
  onOpenFileQuote?: (quote: HostFileQuote) => void;
  bfcacheId: string;
  HeaderBar: HeaderBarSlot;
  TimelineView: TimelineViewSlot;
  Composer: ComposerSlot;
  UploadButton: UploadButtonSlot;
}

// meiva:link ui/web/src/docs/frontend-state/frontend-state.md
function HomeContent({
  contextAvailable,
  contextPanelOpen,
  openContextPanel,
  sidebarCollapsed,
  openSidebar,
  breakpoint,
  store,
  continuation,
  selectedAddress,
  liveAgents,
  liveRoster,
  activityFocus,
  onShowActivity,
  onActivityShown,
  composerRef,
  onQuote: acceptQuote,
  onOpenFileQuote,
  bfcacheId,
  HeaderBar,
  TimelineView,
  Composer,
  UploadButton,
}: HomeContentProps) {
  const browser = useBrowser();
  const wallNow = useWallNow();
  const diagnostics = usePage().diagnostics;
  const { isNarrow, isLarge } = breakpoint;
  const contentColumnMaxWidth = isNarrow ? undefined : CONTENT_COLUMN_MAX_WIDTH_CSS;

  const resumed = continuation?.address === selectedAddress ? continuation : undefined;
  const threadKey = resumed ? `node:${resumed.agent}` : undefined;
  const scrollMemoryKey = threadKey === undefined ? undefined : `${bfcacheId}:agent:${threadKey}`;
  const reloadRestore = useMemo<ReloadRestoreConfig>(
    () => ({ state: "enabled", session: browser.session, now: wallNow }),
    [browser.session, wallNow],
  );
  const [sendScrollSignal, setSendScrollSignal] = useState(0);

  const uploadHandler = useCallback(
    (files: File[]): Promise<void> => {
      if (resumed?.attachmentUploads) {
        useStagedUploads.getState().stage(resumed.agent, files, resumed.attachmentUploads, browser.objectUrls);
      }
      return Promise.resolve();
    },
    [browser.objectUrls, resumed],
  );

  const items = resumed?.items ?? NO_ITEMS;
  const pendingMessages = resumed?.pendingMessages ?? NO_PENDING;

  // meiva:note
  // The bar names the agent in every mode, Inspector included: the mode changes what the
  // right column shows, not which conversation the reader is in, and a title reading
  // "Inspector" made the agent it still belonged to disappear. The mode
  // stays visible in its own pressed toggle and in the column itself.
  // meiva:link ui/web/src/docs/frontend-components/home-shell-chrome/home-shell-chrome.md
  const activeLabel = resumed?.label ?? (selectedAddress !== null ? String(selectedAddress) : "\u2026");
  const timelineWorking = resumed?.hasActiveWork === true;
  const composerMode: "disabled" | "idle" | "busy" = resumed?.canStop ? "busy" : resumed?.canSend ? "idle" : "disabled";

  const activeDescendants = useMemo(() => {
    if (!resumed) return [];
    return descendantTree(
      resumed.agent,
      liveAgents ?? NO_LIVE_AGENTS,
      resumed.inspector?.descendants,
    );
  }, [liveAgents, resumed]);
  const dockSlotRef = useRef<HTMLDivElement>(null);
  const bottomDockRef = useRef<HTMLDivElement>(null);
  const [bottomOverlayHeight, setBottomOverlayHeight] = useState(0);
  useLayoutEffect(() => {
    const slot = dockSlotRef.current;
    const dock = bottomDockRef.current;
    if (!slot || !dock) return;
    const sync = () => setBottomOverlayHeight(overlayHeight(dock, slot));
    sync();
    // meiva:note
    // A size change is reported after layout and before paint. Flushing the render there moves the
    // messages in the frame that shows the dock's new height; a render left for later comes a frame
    // behind.
    // meiva:link ui/web/src/docs/frontend-components/timeline-view/send-anchor.md
    const changed = () => flushSync(sync);
    const stopSlot = browser.size.observe(slot, changed);
    const stopDock = browser.size.observe(dock, changed);
    return () => {
      stopSlot();
      stopDock();
    };
  }, [browser]);

  const unavailableHosts = liveRoster?.unavailableHosts ?? [];
  const notice = liveRoster?.failure ? (
    <InlineError onRetry={liveRoster.failure.retry} retryDisabled={liveRoster.failure.retrying} retryLabel={RETRY}>
      {"Could not load live conversations."}
    </InlineError>
  ) : resumed?.loadFailure ? (
    <InlineError onRetry={resumed.loadFailure.retry} retryLabel={RETRY}>
      {"Could not load this conversation."}
    </InlineError>
  ) : unavailableHosts.length > 0 ? (
    <p role="status" className="text-sm text-muted-foreground">{`Unavailable hosts: ${unavailableHosts.join(", ")}`}</p>
  ) : selectedAddress !== null && !liveRoster?.loading && !resumed ? (
    <p role="status" className="text-sm text-muted-foreground">{"This conversation is unavailable."}</p>
  ) : null;

  return (
    <section className={cn("relative", FLEX, MIN_H_0, FLEX_1, MIN_W_0, OVERFLOW_HIDDEN)}>
      <ErrorBoundary diagnostics={diagnostics}>
        <div data-testid="timeline-surface" className={cn("relative", FLEX, FLEX_COL, FLEX_1, MIN_H_0, MIN_W_0)}>
          {notice && (
            // meiva:note
            // The bar floats over this surface, so the notice starts below it. The timeline moves
            // down by the notice alone: its own top clearance is the part tucked under the bar.
            // meiva:link ui/web/src/docs/frontend-components/home-shell-chrome/home-shell-chrome.md
            <div data-testid="timeline-notice" className={cn("relative z-10 -mb-[var(--bar-clearance)] shrink-0 bg-background", BAR_CLEAR_TOP_PADDING_CLASS)}>
              <div className="mx-auto w-full px-2 pb-2 sm:px-4" style={{ maxWidth: contentColumnMaxWidth }}>{notice}</div>
            </div>
          )}
          <TimelineView
            key={threadKey ?? "unselected"}
            items={items}
            threadKey={threadKey}
            scrollMemoryKey={scrollMemoryKey}
            reloadRestore={reloadRestore}
            turnActive={timelineWorking}
            activeTurnStartedAt={resumed?.activeTurnStartedAt}
            serverClockOffsetMs={resumed?.serverClockOffsetMs}
            hasMoreOlder={resumed?.hasMoreOlder}
            loadingOlder={resumed?.hasMoreOlder && resumed.loadingOlder}
            readerLoadingOlder={resumed?.readerLoadingOlder}
            scrollToBottomSignal={sendScrollSignal}
            onLoadOlder={resumed?.hasMoreOlder ? (origin) => resumed.loadOlder(origin === "reader") : undefined}
            loading={resumed?.loading === true || (liveRoster?.loading === true && selectedAddress === null)}
            revalidating={resumed?.revalidating}
            maxWidthCss={contentColumnMaxWidth}
            onReadingTail={resumed?.onReadingTail}
            quoteAgent={resumed?.agent}
            onQuote={resumed?.available ? acceptQuote : undefined}
            onOpenFileQuote={onOpenFileQuote}
            bottomOverlayHeight={bottomOverlayHeight}
          />
          <HeaderBar
            label={activeLabel}
            onUnhide={resumed?.unhide}
            onOpenSidebar={() => store.setMobileSidebarOpen(true)}
            sidebarCollapsed={sidebarCollapsed}
            onToggleSidebar={openSidebar}
            maxWidthCss={contentColumnMaxWidth}
            pinnedRight={
              isLarge && contextAvailable && !contextPanelOpen ? (
                <ContextPanelToggle open={false} onToggle={openContextPanel} />
              ) : null
            }
          >
            {!isLarge && contextAvailable && <ContextPanelToggle open={false} onToggle={openContextPanel} />}
          </HeaderBar>
          <div
            ref={dockSlotRef}
            data-testid="composer-dock-slot"
            className="relative z-30 shrink-0 bg-background"
            style={{ height: COMPOSER_REST_HEIGHT_CSS }}
          >
            <div
              ref={bottomDockRef}
              data-testid="composer-bottom-dock"
              className="pointer-events-none absolute inset-x-0 bottom-0"
            >
              {resumed && (
                <UnifiedComposerDock
                  key={`dock:${resumed.agent}`}
                  agentId={resumed.agent}
                  maxWidthCss={contentColumnMaxWidth}
                  questions={resumed.pendingQuestions}
                  answerQuestions={resumed.answerQuestions}
                  answerable={resumed.canSend}
                  onQuestionsSettled={resumed.refreshQuestions}
                  onQuestionsChanged={resumed.applyQuestions ?? resumed.refreshQuestions}
                  questionFeedback={resumed.questionFeedback}
                  preservedDraftIds={resumed.inFlightQuestionIds}
                  steps={resumed.steps}
                  shells={resumed.inspector?.shells}
                  schedules={resumed.inspector?.active_schedules}
                  descendants={activeDescendants}
                  descendantCount={resumed.inspector?.active_descendants_count ?? resumed.inspector?.descendants?.length ?? 0}
                  pendingMessages={pendingMessages}
                  pendingReady={resumed.available}
                  host={resumed}
                  onSelectAgent={store.selectAgent}
                  onShowActivity={(agent, section) => {
                    store.selectAgent?.(agent);
                    onShowActivity(agent, section);
                  }}
                  focusSection={activityFocus?.agent === resumed.agent ? activityFocus.section : undefined}
                  onFocusSettled={onActivityShown}
                />
              )}
              <Composer
                ref={composerRef}
                key={`composer:${resumed?.agent ?? "none"}`}
                draftAddress={resumed?.agent}
                diagnostics={diagnostics}
                quoteAddress={resumed?.agent}
                hostUploads={resumed?.attachmentUploads}
                hostCommands={resumed?.hostCommands}
                canSend={resumed?.canSend}
                maxWidthCss={contentColumnMaxWidth}
                mode={composerMode}
                emptyConversation={resumed?.available === true &&
                  !timelineWorking && !resumed.hasMoreOlder && items.length === 0 &&
                  pendingMessages.length === 0 && !resumed.pendingQuestions?.length}
                onSend={(content, files, key, quote) => {
                  if (!resumed) return Promise.resolve(false);
                  setSendScrollSignal((count) => count + 1);
                  return resumed.submit(content, files, key, quote);
                }}
                onStop={() => resumed?.stop()}
                focusToken={store.composerFocusToken}
                suggestions={resumed?.suggestions}
              >
                {resumed?.attachmentUploads && <UploadButton
                  enabled={resumed.canSend}
                  onUpload={uploadHandler}
                />}
              </Composer>
            </div>
          </div>
        </div>
      </ErrorBoundary>
    </section>
  );
}
