"use client";

import { QueryCache, QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { useCallback, useState } from "react";

import { AppUpdateBanner } from "@/components/app/app-settings";
import { ThemeColorSync } from "@/components/shell/theme-color-sync";
import { ToastHost } from "@/components/notifications/toast";
import { MessagesProvider } from "@/i18n/messages-provider";
import { AuthProvider, notifySessionInvalid } from "@/lib/auth/auth-context";
import type { Browser } from "@/lib/browser/browser";
import { BrowserProvider } from "@/lib/browser/browser-provider";
import { browser as systemBrowser } from "@/lib/browser/system-browser";
import type { AppNavigation } from "@/lib/browser/navigation/navigation";
import { NavigationProvider } from "@/lib/browser/navigation/navigation-provider";
import { SystemNavigationProvider } from "@/lib/browser/navigation/system-navigation";
import { ApiError } from "@/lib/transport/api";
import type { ThemeRuntime } from "@/lib/layout/theme-runtime";
import type { Api } from "@/lib/transport/api";
import { NonceProvider } from "@/lib/auth/nonce-context";
import { systemPagePort, systemWallNow } from "@/lib/transport/system-transport";
import type { PagePort } from "@/lib/transport/transport";
import { ApiProvider, PageProvider, WallClockProvider } from "@/lib/transport/transport-context";
import { useStore } from "@/lib/state/store";

// QueryClientProvider: TanStack Query's global cache container; provides
// the data layer for the host reads. useState holds the client instance —
// a module-level `new QueryClient()` would share one client across
// requests under SSR and leak data between users; useState gives each
// mount its own client (standard App Router approach).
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
        // Page switches should hit cache, not refetch: a 5min staleTime keeps a
        // just-visited page's data warm across navigation (polling queries set
        // their own refetchInterval).
        staleTime: 5 * 60_000,
        // Retain inactive (unobserved) query caches long enough that
        // returning to a page after a detour still hot-hits instead of
        // cold-fetching with a spinner.
        gcTime: 30 * 60_000,
        // Default-refetch-on-window-focus would add stray GETs; turn it off
        // and declare refetchInterval explicitly on useQueries that actually
        // want polling (e.g. status).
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
          // recover through their own polls, so a longer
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
  page,
  browser,
}: {
  children: React.ReactNode;
  nonce?: string;
  client: Api;
  page: PagePort;
  browser: Browser;
}) {
  return (
    <BrowserProvider browser={browser}>
      <ApiProvider api={client}>
        <PageProvider page={page}>
          <WallClockProvider wallNow={systemWallNow}>
            <NonceProvider value={nonce}>{children}</NonceProvider>
          </WallClockProvider>
        </PageProvider>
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
// The composition root: it hands the app's one host client to every reader through
// <ApiProvider>. `client` names that input, so a test can compose the same tree with
// its own fake instead of replacing the transport module.
export function Providers({
  children,
  nonce,
  theme,
  client,
  page,
  browser = systemBrowser,
  navigation,
  banner,
  deployLocale,
}: {
  children: React.ReactNode;
  nonce?: string;
  theme: ThemeRuntime;
  client: Api;
  page?: PagePort;
  browser?: Browser;
  navigation?: AppNavigation;
  banner?: React.ReactNode;
  deployLocale?: "en" | "zh";
}) {
  const [queryClient] = useState(() => createQueryClient());
  const clearSession = useCallback(() => {
    queryClient.clear();
    useStore.getState().setActiveId(null);
  }, [queryClient]);
  // meiva:note
  // What rides at the root, and why each is here rather than on a page: the theme colour sync,
  // the app update banner and the toast host (an error must reach the user on every route).
  const [pagePort] = useState(() => page ?? systemPagePort());
  return (
    <NavigationRoot navigation={navigation}>
      <RootContexts nonce={nonce} client={client} page={pagePort} browser={browser}>
        <QueryClientProvider client={queryClient}>
          <AuthProvider onSessionEnd={clearSession}>
            <theme.Provider nonce={nonce}>
              <MessagesProvider deployLocale={deployLocale}>
                <ThemedSlots theme={theme} />
                <AppUpdateBanner />
                {banner}
                {children}
                <ToastHost />
              </MessagesProvider>
            </theme.Provider>
          </AuthProvider>
        </QueryClientProvider>
      </RootContexts>
    </NavigationRoot>
  );
}

// meiva:note
// The surface that paints from the current scheme takes it as a value: this is the one place that
// reads the theme provider, so it is driven by a prop a test can set.
// meiva:link ui/web/src/docs/frontend-components/palette.md
function ThemedSlots({ theme }: { theme: ThemeRuntime }) {
  return <ThemeColorSync resolvedTheme={theme.useResolvedTheme()} />;
}
