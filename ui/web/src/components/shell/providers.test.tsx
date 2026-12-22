// Providers: QueryClient defaults + root provider composition.

import { QueryClientProvider, useQuery, useQueryClient, type QueryClient } from "@tanstack/react-query";
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import { useEffect } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";


// meiva:note
// The theme service `app/layout.tsx` mounts is next-themes; jsdom has no matchMedia for its
// bootstrap, so the tree is composed with the provider below instead — the same input the
// composition root passes, not a replaced module. It renders its children and answers one scheme.
const fakeTheme: ThemeRuntime = {
  Provider: ({ children, nonce }) => (
    <div data-testid="theme-provider" data-nonce={nonce}>{children}</div>
  ),
  useResolvedTheme: () => "light",
};

import { ApiError } from "@/lib/transport/api";
import { AuthProvider, useAuth } from "@/lib/auth/auth-context";
import { useNonce } from "@/lib/auth/nonce-context";
import { ApiProvider, useApi } from "@/lib/transport/transport-context";
import { fakeNavigation } from "@/lib/browser/navigation/testing";
import { fakeBrowser } from "@/lib/browser/testing";
import { useStagedUploads } from "@/lib/state/staged-uploads";
import type { ThemeRuntime } from "@/lib/layout/theme-runtime";
import { resetTransport, transport as fakeTransport } from "@/lib/transport/tests/fake-api";
import { fakePagePort } from "@/test-support/page";

import { createQueryClient, Providers } from "./providers";

// meiva:note
// The tree's navigation value: the real one comes from the app router, which does not exist in this
// suite, so the composition root is given one — the same way it is given a client and a page.
const navigation = fakeNavigation();

const clients = new Set<QueryClient>();
const originalLang = document.documentElement.lang;

beforeEach(() => {
  vi.clearAllMocks();
  resetTransport();
});

afterEach(() => {
  cleanup();
  for (const client of clients) client.clear();
  clients.clear();
  document.documentElement.lang = originalLang;
  vi.restoreAllMocks();
  vi.useRealTimers();
});

function testQueryClient() {
  const client = createQueryClient();
  clients.add(client);
  return client;
}

function RootProbe() {
  const client = useQueryClient();
  const provided = useApi();
  const { status } = useAuth();
  useEffect(() => { clients.add(client); }, [client]);
  return (
    <>
      <span data-testid="auth-status">{status}</span>
      <span data-testid="provider-client" data-is-app-client={String(provided === fakeTransport)} />
    </>
  );
}

function QueryProbe({ queryFn }: { queryFn: () => Promise<unknown> }) {
  useQuery({ queryKey: ["query-client-probe"], queryFn });
  return null;
}

describe("QueryClient defaults", () => {
  it("routes a 401 to auth without retrying the query", async () => {
    fakeTransport.checkAuth.mockResolvedValue({ authenticated: true });
    const queryFn = vi
      .fn()
      .mockRejectedValue(new ApiError(401, "authentication required"));
    function AuthedProbe() {
      const { status } = useAuth();
      return (
        <>
          <span data-testid="auth-status">{status}</span>
          {status === "authenticated" ? <QueryProbe queryFn={queryFn} /> : null}
        </>
      );
    }

    render(
      <ApiProvider api={fakeTransport}>
        <QueryClientProvider client={testQueryClient()}>
          <AuthProvider>
            <AuthedProbe />
          </AuthProvider>
        </QueryClientProvider>
      </ApiProvider>,
    );

    await waitFor(() => expect(queryFn).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(screen.getByTestId("auth-status").textContent).toBe("unauthenticated"));
    expect(queryFn).toHaveBeenCalledTimes(1);
  });

  it("caps transient-failure retries at two (three attempts)", async () => {
    vi.useFakeTimers();
    const queryFn = vi.fn().mockRejectedValue(new TypeError("Failed to fetch"));

    render(
      <QueryClientProvider client={testQueryClient()}>
        <QueryProbe queryFn={queryFn} />
      </QueryClientProvider>,
    );

    await act(async () => {
      await vi.advanceTimersByTimeAsync(10_000);
    });
    expect(queryFn).toHaveBeenCalledTimes(3);
  });

  it("retries only transient statuses and caps the retry delay", () => {
    const client = testQueryClient();
    const retry = client.getDefaultOptions().queries?.retry as (
      failureCount: number,
      error: unknown,
    ) => boolean;
    expect(retry(0, new ApiError(401, "auth"))).toBe(false);
    expect(retry(0, new ApiError(404, "not found"))).toBe(false);
    expect(retry(0, new ApiError(422, "unprocessable"))).toBe(false);
    expect(retry(0, new ApiError(408, "timeout"))).toBe(true);
    expect(retry(0, new ApiError(429, "rate limited"))).toBe(true);
    expect(retry(0, new ApiError(503, "unavailable"))).toBe(true);
    expect(retry(1, new TypeError("Failed to fetch"))).toBe(true);
    expect(retry(2, new TypeError("Failed to fetch"))).toBe(false);
    const retryDelay = client.getDefaultOptions().queries?.retryDelay as (n: number) => number;
    expect(retryDelay(0)).toBe(1_000);
    expect(retryDelay(1)).toBe(2_000);
    expect(retryDelay(6)).toBe(8_000);
  });
});

describe("Providers", () => {
  it("drops staged attachments when the session ends", async () => {
    fakeTransport.checkAuth.mockResolvedValue({ authenticated: true });
    fakeTransport.logout.mockResolvedValue(undefined);
    let signal: AbortSignal | undefined;
    useStagedUploads.getState().stage(
      "0190a000-0000-7000-8000-000000000001",
      [new File(["x"], "notes.txt", { type: "text/plain" })],
      {
        stage: (_file, _progress, current) => { signal = current; return new Promise(() => undefined); },
        discard: () => Promise.resolve(),
      },
      fakeBrowser().objectUrls,
    );
    function LogoutProbe() {
      const { logout } = useAuth();
      return <button type="button" onClick={() => void logout()}>log out</button>;
    }
    render(
      <Providers client={fakeTransport} page={fakePagePort()} navigation={navigation} theme={fakeTheme}>
        <LogoutProbe />
      </Providers>,
    );
    expect(signal?.aborted).toBe(false);
    act(() => { screen.getByRole("button", { name: "log out" }).click(); });
    await waitFor(() => expect(useStagedUploads.getState().byAgent).toEqual({}));
    expect(signal?.aborted).toBe(true);
  });

  it("passes children through and provides the running app's client", () => {
    const view = render(
      <Providers client={fakeTransport} page={fakePagePort()} navigation={navigation} theme={fakeTheme}>
        <RootProbe />
        <span data-testid="child">child</span>
      </Providers>,
    );
    expect(screen.getByTestId("child")).toBeTruthy();
    // meiva:note
    // The composition root's job is to hand the app's own client to every reader, so this
    // asserts the identity the provider supplies rather than counting calls on a replaced module.
    expect(screen.getByTestId("provider-client").getAttribute("data-is-app-client")).toBe("true");
    view.unmount();
    for (const client of clients) {
      expect(client.getQueryCache().getAll().every((query) => query.getObserversCount() === 0)).toBe(true);
    }
  });

  it("passes the request nonce to the theme bootstrap script", () => {
    render(
      <Providers
        client={fakeTransport}
        page={fakePagePort()}
        navigation={navigation}
        nonce="request-nonce"
        theme={fakeTheme}
      >
        <RootProbe />
        <span>child</span>
      </Providers>,
    );

    expect(screen.getByTestId("theme-provider").dataset.nonce).toBe("request-nonce");
  });

  it("exposes the request nonce to the subtree", () => {
    function NonceProbe() {
      return <span data-testid="nonce-probe">{useNonce() ?? "(none)"}</span>;
    }

    render(
      <Providers
        client={fakeTransport}
        page={fakePagePort()}
        navigation={navigation}
        nonce="request-nonce"
        theme={fakeTheme}
      >
        <RootProbe />
        <NonceProbe />
      </Providers>,
    );

    expect(screen.getByTestId("nonce-probe").textContent).toBe("request-nonce");
  });
});
