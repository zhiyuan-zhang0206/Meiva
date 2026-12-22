// meiva:note
// The sidebar tests' scenario: the props the page hands the rail, the values the
// environment answers with (the page's media, the host's usage read), and nothing that
// replaces a module. `wrap` composes the app's real providers -- browser, transport, query
// cache -- and seeds each value on the owner that holds it in production: the drawer/search
// selection in the zustand store, usage on the host answer, the viewport on the fake browser.
import type { ReactElement } from "react";
import { vi } from "vitest";

import type { ConversationAddress, LiveHostUsage } from "@/lib/contracts/types";
import { BREAKPOINT_LG_PX, BREAKPOINT_MD_PX, BREAKPOINT_WIDE_PX } from "@/lib/layout/breakpoint";
import { useStore } from "@/lib/state/store";
import { fakeNavigation, navigationWrapper } from "@/lib/browser/navigation/testing";
import { fakeBrowser } from "@/test-support/browser";
import { renderWithProviders } from "@/test-support/render";
import { resetTransport, transport } from "@/lib/transport/tests/fake-api";

// meiva:note
// The instant the page reports as "now". Fixed, so a surface that formats a duration against
// the clock renders the same text on every run.
export const SCENARIO_NOW = Date.parse("2026-05-20T00:00:00Z");

// meiva:note
// The queries the breakpoint hook asks, spelled from the one place their widths are defined, so
// a breakpoint change moves the scenarios with it instead of silently leaving them behind.
function tierQuery(width: number): string {
  return `(min-width: ${width}px)`;
}

// meiva:note
// The page a desktop rail reads: md/lg/wide all match.
const WIDE_MEDIA = {
  [tierQuery(BREAKPOINT_MD_PX)]: true,
  [tierQuery(BREAKPOINT_LG_PX)]: true,
  [tierQuery(BREAKPOINT_WIDE_PX)]: true,
};

// meiva:note
// The page a phone reads: none of the desktop tiers match, so the drawer mounts.
export const NARROW_MEDIA = {
  [tierQuery(BREAKPOINT_MD_PX)]: false,
  [tierQuery(BREAKPOINT_LG_PX)]: false,
  [tierQuery(BREAKPOINT_WIDE_PX)]: false,
};

// meiva:note
// The scenario a sidebar test sets up: first the props the page hands the rail, then the
// values the environment answers with (the viewport).
export const state = {
  activeId: null as ConversationAddress | null,
  isLoading: false,
  mobileSidebarOpen: false,
  searchQuery: "",
  media: WIDE_MEDIA as Record<string, boolean>,
};

// meiva:note
// Where the rail sends the page: the record of its moves, so a route assertion reads the call the
// component made (`push` or `replace`) and its target, not a spy wired into a module mock.
const navigation = fakeNavigation();

export function wrap(
  ui: ReactElement,
  {
    activeId = state.activeId,
    mobileSidebarOpen = state.mobileSidebarOpen,
    media = state.media,
  }: Partial<Pick<typeof state, "activeId" | "mobileSidebarOpen" | "media">> = {},
) {
  // meiva:note
  // The host's Usage read stays pending unless a test answers it: a rejected read would render
  // the error state a test asserts only when it asks for one.
  transport.nodeStatus.usage.mockImplementation(() => new Promise<LiveHostUsage>(() => undefined));
  useStore.setState({
    activeId,
    mobileSidebarOpen,
    searchQuery: state.searchQuery,
  });
  return renderWithProviders(ui, {
    browser: fakeBrowser({ media }),
    wallNow: () => SCENARIO_NOW,
    wrapper: navigationWrapper(navigation),
  });
}

// meiva:note
// The props the page hands the rail besides the roster; spread before a test's own props.
export const handlers = {
  get isLoading(): boolean {
    return state.isLoading;
  },
};

export function resetSidebarTestState(): void {
  resetTransport();
  vi.clearAllMocks();
  window.localStorage.clear();
  navigation.moves.length = 0;
  state.activeId = null;
  state.isLoading = false;
  state.mobileSidebarOpen = false;
  state.searchQuery = "";
  state.media = WIDE_MEDIA;
  useStore.setState({ activeId: null, creatingAgent: false, mobileSidebarOpen: false, searchQuery: "" });
}

// meiva:note
// Radix menus reach for pointer capture and scrolling that happy-dom does not implement.
export function installMenuPolyfills(): void {
  Element.prototype.hasPointerCapture = () => false;
  Element.prototype.setPointerCapture = () => undefined;
  Element.prototype.releasePointerCapture = () => undefined;
  Element.prototype.scrollIntoView = () => undefined;
}
