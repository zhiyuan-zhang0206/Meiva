"use client";

import { QueryCache, QueryClient, QueryClientProvider, useQueryClient } from "@tanstack/react-query";
import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";

import { AppUpdateBanner } from "@/components/app/app-settings";
import { AppConnectionBanner } from "@/components/connection/app-connection-banner";
import { ThemeColorSync } from "@/components/shell/theme-color-sync";
import { ToastHost } from "@/components/notifications/toast";
import { MessagesProvider } from "@/i18n/messages-provider";
import { AuthProvider, notifySessionInvalid, useAuth } from "@/lib/auth/auth-context";
import type { Browser } from "@/lib/browser/browser";
import { BrowserProvider } from "@/lib/browser/browser-provider";
import { browser as systemBrowser } from "@/lib/browser/system-browser";
import type { AppNavigation } from "@/lib/browser/navigation/navigation";
import { NavigationProvider } from "@/lib/browser/navigation/navigation-provider";
import { SystemNavigationProvider } from "@/lib/browser/navigation/system-navigation";
import { API_BASE, ApiError, api } from "@/lib/transport/api";
import { normalizeThemeMode, type ThemeMode, type ThemeRuntime } from "@/lib/layout/theme-runtime";
import type { Api } from "@/lib/transport/api";
import { useDocumentVisible } from "@/lib/layout/use-document-visible";
import { NonceProvider } from "@/lib/auth/nonce-context";
import { RuntimeTimelinePoolProvider } from "@/lib/timeline/use-runtime-timeline";
import { StreamHub } from "@/lib/transport/stream/stream-hub";
import { systemStreamTransport } from "@/lib/transport/system-transport";
import { ApiProvider, StreamHubProvider, WallClockProvider } from "@/lib/transport/transport-context";
import { EventStreamProvider, SseRuntimeContext } from "@/lib/transport/useEventStream";
import { initTelemetry } from "@/lib/telemetry/telemetry";
import { setNavFallbackMs, useNavTimingReport } from "@/lib/telemetry/nav-timing";
import { SEPARATE_SSE_CHANNELS } from "@/lib/state/sse-merge";
import { legacyConversationId } from "@/lib/contracts/types";
import { useStore } from "@/lib/state/store";
import { SETTINGS_QUERY_KEY, useUserSettings } from "@/lib/state/use-user-settings";

// QueryClientProvider: TanStack Query's global cache container; provides
// the data layer for hooks like useAgents (replaces the manual useState
// + setInterval polling pattern). useState holds the client instance —
// a module-level `new QueryClient()` would share one client across
// requests under SSR and leak data between users; useState gives each
// mount its own client (standard App Router approach).
//
// EventStreamProvider lives here, above the route tree, so the global
// `/api/system` broadcast survives page navigation (Main / Fleet / Settings /
// Memory share one EventSource instead of tearing it down and reopening on
// every switch; it does close while the tab is hidden — useEventStream.tsx).
// The fold owner (useFoldOwner inside EventStreamProvider) is the single root
// writer folding SSE into the query caches. The all-events, high-frequency
// stream stays scoped to the conversation view (page.tsx).
//
// AppConnectionBanner also rides that connection here at the root, so
// disconnect/recovery chrome protects every page, not just the home view.
export function createQueryClient(): QueryClient {
  return new QueryClient({
    queryCache: new QueryCache({
      onError: (error) => {
        if (error instanceof ApiError && error.status === 401) {
          notifySessionInvalid();
        }
      },
    }),
    defaultOptions: {
      queries: {
        // Page switches should hit cache, not refetch: with the global
        // connection now persistent, a 5min staleTime keeps a just-visited
        // page's data warm across navigation (SSE-driven queries override
        // to Infinity; polling queries set their own refetchInterval).
        staleTime: 5 * 60_000,
        // Retain inactive (unobserved) query caches long enough that
        // returning to a page after a detour still hot-hits instead of
        // cold-fetching with a spinner.
        gcTime: 30 * 60_000,
        // Default-refetch-on-window-focus would shadow SSE-pushed
        // live data (e.g. timeline) with stray GETs; turn it off and
        // declare refetchInterval explicitly on useQueries that
        // actually want polling (e.g. status).
        refetchOnWindowFocus: false,
        retry: (failureCount, error) => {
          if (error instanceof ApiError) {
            // Task #1326: a 401 is not transient; retrying amplifies it into a poll storm.
            if (error.status === 401) return false;
            // Other 4xx answers are deterministic too — a retry re-hits the
            // same answer once per poll cadence. Only 408/429 ask for one.
            if (error.status < 500 && error.status !== 408 && error.status !== 429) {
              return false;
            }
          }
          // Task #3895: transient failures get at most two retries. Read paths
          // recover through their own polls / SSE invalidations, so a longer
          // burst against a struggling backend only multiplies load.
          return failureCount < 2;
        },
        // Capped exponential backoff (1s, 2s), so a failing request's retries
        // cannot spread past its poll interval into the next cycle.
        retryDelay: (attempt) => Math.min(1_000 * 2 ** attempt, 8_000),
      },
    },
  });
}

function RootContexts({
  children,
  nonce,
  client,
  hub,
  browser,
  frozenChat,
}: {
  children: React.ReactNode;
  nonce?: string;
  client: Api;
  hub: StreamHub;
  browser: Browser;
  frozenChat: boolean;
}) {
  const wallNow = useCallback(() => hub.transport.wallNow(), [hub]);
  return (
    <BrowserProvider browser={browser}>
      <ApiProvider api={client} frozenChat={frozenChat}>
        <StreamHubProvider hub={hub}>
          <WallClockProvider wallNow={wallNow}>
            <RuntimeTimelinePoolProvider>
              <NonceProvider value={nonce}>{children}</NonceProvider>
            </RuntimeTimelinePoolProvider>
          </WallClockProvider>
        </StreamHubProvider>
      </ApiProvider>
    </BrowserProvider>
  );
}

// meiva:note
// The navigation value the app's surfaces read: the real one comes from the app router, and a test
// that renders this tree hands in its own, the same way it hands in `client` and `browser`.
function NavigationRoot({
  navigation,
  children,
}: {
  navigation?: AppNavigation;
  children: React.ReactNode;
}) {
  return navigation === undefined ? (
    <SystemNavigationProvider>{children}</SystemNavigationProvider>
  ) : (
    <NavigationProvider navigation={navigation}>{children}</NavigationProvider>
  );
}

// meiva:note
// The composition root: it builds the app's one gateway client and hands it to every reader
// through <ApiProvider>. `client` names that input, so a test can compose the same tree with
// its own fake instead of replacing the transport module.
export function Providers({
  children,
  nonce,
  theme,
  client = api,
  hub,
  browser = systemBrowser,
  navigation,
  frozenChat = false,
}: {
  children: React.ReactNode;
  nonce?: string;
  theme: ThemeRuntime;
  client?: Api;
  hub?: StreamHub;
  browser?: Browser;
  navigation?: AppNavigation;
  frozenChat?: boolean;
}) {
  const [queryClient] = useState(() => createQueryClient());
  const clearSession = useCallback(() => {
    queryClient.clear();
    useStore.getState().setActiveId(null);
  }, [queryClient]);
  // meiva:note
  // Telemetry uses the legacy transport singleton. A frozen Chat session has no legacy connection.
  // meiva:link ui/web/src/docs/frontend.md
  useLayoutEffect(() => initTelemetry(frozenChat ? null : systemBrowser), [frozenChat]);
  // meiva:note
  // What rides at the root, and why each is here rather than on a page: the theme colour sync,
  // the navigation timing report, the connection banner, the toast host (an error must reach the
  // user on every route).
  const [streamHub] = useState(
    () =>
      hub ??
      new StreamHub(
        systemStreamTransport(),
        { checkAuth: () => client.checkAuth(), sessionInvalid: notifySessionInvalid },
        API_BASE,
      ),
  );
  return (
    <NavigationRoot navigation={navigation}>
      <RootContexts nonce={nonce} client={client} hub={streamHub} browser={browser} frozenChat={frozenChat}>
        <QueryClientProvider client={queryClient}>
          <AuthProvider onSessionEnd={frozenChat ? clearSession : undefined}>
            <RootEventStreams snapshotOnly={frozenChat}>
              <theme.Provider nonce={nonce}>
                <MessagesProvider>
                  <ThemedSlots theme={theme} />
                  <NavTimingReporter />
                  {!frozenChat && <AppConnectionBanner />}
                  <AppUpdateBanner />
                  {children}
                  <ToastHost />
                </MessagesProvider>
              </theme.Provider>
            </RootEventStreams>
          </AuthProvider>
        </QueryClientProvider>
      </RootContexts>
    </NavigationRoot>
  );
}

function RootEventStreams({ children, snapshotOnly }: { children: React.ReactNode; snapshotOnly: boolean }) {
  const { status: authStatus } = useAuth();
  const isVisible = useDocumentVisible();
  const activeId = useStore((state) => legacyConversationId(state.activeId));
  const reconnectNonce = useStore((state) => state.reconnectNonce);
  const bumpReconnect = useStore((state) => state.bumpReconnect);
  const runtime = {
    authStatus,
    isVisible,
    snapshotOnly,
    activeId,
    reconnectNonce,
    bumpReconnect,
    mergedChannels: SEPARATE_SSE_CHANNELS,
  };
  return (
    <SseRuntimeContext.Provider value={runtime}>
      <EventStreamProvider>{children}</EventStreamProvider>
    </SseRuntimeContext.Provider>
  );
}

// meiva:note
// The surface that paints from the current scheme takes it as a value: this is the one place that
// reads the theme provider, so it is driven by a prop a test can set. It pushes the
// DB-backed `display.theme` preference into the theme runtime only on initial hydration or when this
// tab's own `display.theme` changes, and invalidates `SETTINGS_QUERY_KEY` once when `activeTheme`
// moves externally via cross-tab `localStorage` sync so background tabs never ping-pong.
// meiva:link ui/web/src/docs/frontend-components/palette.md
function ThemedSlots({ theme }: { theme: ThemeRuntime }) {
  const queryClient = useQueryClient();
  const resolvedTheme = theme.useResolvedTheme();
  const themeMode = theme.useThemeMode?.();
  const { settings, isLoading } = useUserSettings();
  const desiredTheme = normalizeThemeMode(settings["display.theme"]);
  const activeTheme = themeMode?.theme;
  const applyTheme = themeMode?.setTheme;
  const appliedDesiredRef = useRef<ThemeMode | null>(null);
  const lastInvalidatedExternalRef = useRef<ThemeMode | null>(null);
  useEffect(() => {
    if (isLoading || !applyTheme) return;
    if (appliedDesiredRef.current !== desiredTheme) {
      appliedDesiredRef.current = desiredTheme;
      lastInvalidatedExternalRef.current = null;
      if (activeTheme !== desiredTheme) {
        applyTheme(desiredTheme);
      }
      return;
    }
    if (!activeTheme) return;
    const normalizedActive = normalizeThemeMode(activeTheme);
    if (normalizedActive === desiredTheme) {
      lastInvalidatedExternalRef.current = null;
      return;
    }
    if (lastInvalidatedExternalRef.current !== normalizedActive) {
      lastInvalidatedExternalRef.current = normalizedActive;
      void queryClient.invalidateQueries({ queryKey: SETTINGS_QUERY_KEY });
    }
  }, [isLoading, applyTheme, activeTheme, desiredTheme, queryClient]);
  return <ThemeColorSync resolvedTheme={resolvedTheme} />;
}

function NavTimingReporter() {
  const { settings } = useUserSettings();
  useNavTimingReport();
  setNavFallbackMs(Number(settings["behavior.navFallbackMs"] ?? 0));
  return null;
}
