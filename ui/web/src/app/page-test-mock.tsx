import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup } from "@testing-library/react";

import { renderWithBrowser } from "@/test-support/render";
import type { ComponentProps, ReactNode } from "react";
import { vi } from "vitest";

import type { UploadButton as UploadButtonComponent } from "@/components/conversation/upload-button";
import type { HeaderBar as HeaderBarComponent } from "@/components/shell/header-bar";
import type { TimelineView as TimelineViewComponent } from "@/components/timeline";
import type { BackendTimelineItem, ChatQuote } from "@/lib/contracts/types";
import { HomePageView } from "./home-view";
import type { HomePageProps } from "./home-view";
export { HomePageView };
import { resetTransport } from "@/lib/transport/tests/fake-api";
import { fakePagePort } from "@/test-support/page";
import { PageProvider, WallClockProvider, type LiveContinuationView } from "@/lib/transport/transport-context";

// meiva:note
// The values a test steers. Each one becomes a required input of the home surface
// (`homePageProps` below); no test replaces a module to reach them.
export const hooksState = {
  isLarge: true,
  isDesktop: true,
  showToast: vi.fn(),
  focusComposer: vi.fn(),
  setMobileSidebarOpen: vi.fn(),
  sidebarOpen: true,
  sidebarSetOpen: vi.fn(),
  contextPanelOpen: false,
  contextPanelSetOpen: vi.fn(),
  bfcacheId: "_b_test_",
};

export function ComposerMock({
  mode,
  onSend,
  onStop,
  stageQueue,
  children,
  maxWidthCss,
  suggestions,
}: {
  suggestions?: readonly string[] | null;
  mode: string;
  onSend: (content: string, files: string[], key: string, quote?: ChatQuote) => Promise<boolean>;
  onStop: () => void;
  stageQueue?: { seq: number; files: readonly File[] } | null;
  children?: ReactNode;
  maxWidthCss?: string;
}) {
  return (
    <div
      data-testid="composer"
      data-mode={mode}
      data-max-width={maxWidthCss ?? "undefined"}
      data-suggestion={suggestions?.join("|") ?? ""}
      data-stage-seq={String(stageQueue?.seq ?? 0)}
      data-stage-files={stageQueue?.files.map((f) => f.name).join(",") ?? ""}
    >
      <textarea data-testid="composer-paste-target" />
      <button data-testid="composer-send-multi" onClick={() => void onSend("/compact /update", [], "test-client-message-id")}>send multi</button>
      <button data-testid="composer-send-plain" onClick={() => void onSend("plain text", [], "test-client-message-id")}>send plain</button>
      <button data-testid="composer-stop" onClick={() => onStop()}>stop</button>
      {children}
    </div>
  );
}

// meiva:note
// A timeline row with the fields the surface reads; the rest are the contract's defaults.
// meiva:link ui/web/src/docs/frontend-state/frontend-state.md
export function makeItem(
  overrides: Pick<BackendTimelineItem, "item_id" | "kind" | "payload"> & Partial<BackendTimelineItem>,
): BackendTimelineItem {
  return { show_timestamp: true, source: null, created_at: null, inbound_id: null, ...overrides };
}

// meiva:note
// A live conversation the host has resumed, idle and empty unless the test says otherwise.
export function makeContinuation(overrides: Partial<LiveContinuationView> = {}): LiveContinuationView {
  return {
    address: 405,
    agent: "0190a000-0000-7000-8000-000000000305",
    label: "an agent",
    available: true,
    loading: false,
    items: [],
    status: null,
    hasActiveWork: false,
    canSend: true,
    canStop: false,
    hasMoreOlder: false,
    loadingOlder: false,
    readerLoadingOlder: false,
    loadOlder: vi.fn(),
    submit: vi.fn().mockResolvedValue(true),
    stop: vi.fn(),
    readDocument: () => Promise.resolve({ content: null, modified_at: null }),
    ...overrides,
  };
}

// meiva:note
// Hand-written stand-ins for the children the surface renders. The surface takes each one as a
// required prop, so a test watches the props it computed by looking at these instead of replacing
// the production module they came from.
export function AgentSidebarMock() {
  return <nav data-testid="agent-sidebar" />;
}

export function HeaderBarMock({ label, children, maxWidthCss, pinnedRight, sidebarCollapsed, onToggleSidebar }: ComponentProps<typeof HeaderBarComponent>) {
  return (
    <header
      data-testid="header-bar"
      data-label={label}
      data-sidebar-collapsed={sidebarCollapsed ? "1" : "0"}
      style={maxWidthCss ? { maxWidth: maxWidthCss } : undefined}
    >
      {sidebarCollapsed && onToggleSidebar ? (
        <button type="button" data-testid="sidebar-toggle" aria-label="Show sidebar" onClick={onToggleSidebar} />
      ) : null}
      {pinnedRight ? <div data-testid="header-pinned-right">{pinnedRight}</div> : null}
      {children}
    </header>
  );
}

export function TimelineViewMock({ turnActive, maxWidthCss, items }: ComponentProps<typeof TimelineViewComponent>) {
  return (
    <div
      data-testid="timeline"
      data-turn-active={turnActive ? "1" : "0"}
      data-item-count={items.length}
      style={maxWidthCss ? { maxWidth: maxWidthCss } : undefined}
    />
  );
}

export function UploadButtonMock({ enabled, onUpload }: ComponentProps<typeof UploadButtonComponent>) {
  return (
    <button
      type="button"
      data-testid="upload-button"
      disabled={!enabled}
      onClick={() => void onUpload([new File(["x"], "picked.txt", { type: "text/plain" })])}
    />
  );
}

// meiva:note
// Every value the surface reads arrives here, and every movable child is one of the stand-ins
// above. A test that wants a different reading sets the field on `hooksState` before rendering,
// or overrides a prop.
export function homePageProps(): HomePageProps {
  const state = hooksState;
  return {
    store: {
      focusComposer: state.focusComposer,
      composerFocusToken: 0,
      setMobileSidebarOpen: state.setMobileSidebarOpen,
    },
    breakpoint: { isNarrow: !state.isDesktop, isLarge: state.isLarge },
    selectedAddress: null,
    bfcacheId: state.bfcacheId,
    sidebar: { open: state.sidebarOpen, setOpen: state.sidebarSetOpen },
    contextPanel: { open: state.contextPanelOpen, setOpen: state.contextPanelSetOpen },
    AgentSidebar: AgentSidebarMock,
    HeaderBar: HeaderBarMock,
    TimelineView: TimelineViewMock,
    Composer: ComposerMock,
    UploadButton: UploadButtonMock,
  };
}

// meiva:note
// The home surface as a test renders it: the real one, with the values `hooksState` holds.
// meiva:link ui/web/src/docs/frontend-state/frontend-state.md
export function HomePageBound(overrides: Partial<HomePageProps> = {}) {
  return <HomePageView {...homePageProps()} {...overrides} />;
}

export function cleanupHomePageTest(): void {
  cleanup();
}

// meiva:note
// The home surface renders the shared-context column, which ages its document on the page's clock,
// and reports render failures to the page's diagnostics.
export function wrap(ui: React.ReactElement) {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  const page = fakePagePort();
  const tree = (node: React.ReactElement) => (
    <PageProvider page={page}>
      <WallClockProvider wallNow={() => Date.now()}>
        <QueryClientProvider client={qc}>{node}</QueryClientProvider>
      </WallClockProvider>
    </PageProvider>
  );
  const view = renderWithBrowser(tree(ui));
  return { ...view, page, rerender: (next: React.ReactElement) => view.rerender(tree(next)) };
}

export function resetHomePageTestState(): void {
  resetTransport();
  vi.clearAllMocks();
  window.sessionStorage.clear();
  hooksState.isLarge = true;
  hooksState.isDesktop = true;
  hooksState.sidebarOpen = true;
  hooksState.contextPanelOpen = false;
}
