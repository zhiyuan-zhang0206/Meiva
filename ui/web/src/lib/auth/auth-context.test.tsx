// AuthProvider / useAuth tests.
//
// Pins the auth state machine: mount -> checkAuth resolves the initial status;
// login() flips to authenticated on success and reports "invalid-credentials"
// vs. "network-error" on failure depending on what api.login threw; logout()
// always lands on unauthenticated. api is mocked so no network runs.

// meiva:note
// @vitest-environment happy-dom

import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { ApiError, type Api } from "../transport/api";
import { transport } from "@/lib/transport/tests/fake-api";
import { ApiProvider } from "../transport/transport-context";
import { AuthProvider, notifySessionInvalid, useAuth } from "./auth-context";

const checkAuth = vi.fn<Api["checkAuth"]>();
const login = vi.fn<Api["login"]>();
const logout = vi.fn<Api["logout"]>();
const testApi: Api = {
  ...transport,
  checkAuth,
  login,
  logout,
};
function wrapper({ children }: { children: React.ReactNode }) {
  return (
    <ApiProvider api={testApi}>
      <AuthProvider>{children}</AuthProvider>
    </ApiProvider>
  );
}

beforeEach(() => {
  checkAuth.mockReset();
  login.mockReset();
  logout.mockReset();
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

describe("AuthProvider mount check", () => {
  it("resolves to authenticated when checkAuth says so", async () => {
    checkAuth.mockResolvedValue({ authenticated: true });
    const { result } = renderHook(() => useAuth(), { wrapper });
    expect(result.current.status).toBe("loading");
    expect(result.current.reconnecting).toBe(false);
    await waitFor(() => expect(result.current.status).toBe("authenticated"));
    expect(result.current.reconnecting).toBe(false);
  });

  it("resolves to unauthenticated when checkAuth says so", async () => {
    checkAuth.mockResolvedValue({ authenticated: false });
    const { result } = renderHook(() => useAuth(), { wrapper });
    await waitFor(() => expect(result.current.status).toBe("unauthenticated"));
    expect(result.current.reconnecting).toBe(false);
  });

  it("fails closed on non-retryable 401/403 from checkAuth", async () => {
    checkAuth.mockRejectedValue(new ApiError(401, "HTTP 401: unauthorized"));
    const { result } = renderHook(() => useAuth(), { wrapper });
    await waitFor(() => expect(result.current.status).toBe("unauthenticated"));
    expect(result.current.reconnecting).toBe(false);
    expect(checkAuth).toHaveBeenCalledTimes(1);
  });

  it("keeps loading and retries when checkAuth hits a transient network error", async () => {
    vi.useFakeTimers();
    checkAuth
      .mockRejectedValueOnce(new Error("network"))
      .mockRejectedValueOnce(new ApiError(500, "HTTP 500: ECONNREFUSED"))
      .mockResolvedValueOnce({ authenticated: true });
    const { result } = renderHook(() => useAuth(), { wrapper });

    await act(async () => {
      await Promise.resolve();
    });
    expect(result.current.status).toBe("loading");
    expect(result.current.reconnecting).toBe(true);
    expect(checkAuth).toHaveBeenCalledTimes(1);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(500);
    });
    expect(result.current.status).toBe("loading");
    expect(result.current.reconnecting).toBe(true);
    expect(checkAuth).toHaveBeenCalledTimes(2);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(1000);
    });
    expect(result.current.status).toBe("authenticated");
    expect(result.current.reconnecting).toBe(false);
    expect(checkAuth).toHaveBeenCalledTimes(3);
  });

  it("resolves to unauthenticated after recovery if the host says the session is gone", async () => {
    vi.useFakeTimers();
    checkAuth
      .mockRejectedValueOnce(new ApiError(503, "HTTP 503: restarting"))
      .mockResolvedValueOnce({ authenticated: false });
    const { result } = renderHook(() => useAuth(), { wrapper });

    await act(async () => {
      await Promise.resolve();
    });
    expect(result.current.status).toBe("loading");
    expect(result.current.reconnecting).toBe(true);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(500);
    });
    expect(result.current.status).toBe("unauthenticated");
    expect(result.current.reconnecting).toBe(false);
  });

  it("stops retrying when unmounted during transient outage", async () => {
    vi.useFakeTimers();
    checkAuth.mockRejectedValue(new ApiError(502, "HTTP 502: Bad Gateway"));
    const { unmount } = renderHook(() => useAuth(), { wrapper });

    await act(async () => {
      await Promise.resolve();
    });
    expect(checkAuth).toHaveBeenCalledTimes(1);

    unmount();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(5000);
    });
    expect(checkAuth).toHaveBeenCalledTimes(1);
  });
});

describe("login / logout", () => {
  it("login success flips status to authenticated and returns 'ok'", async () => {
    checkAuth.mockResolvedValue({ authenticated: false });
    login.mockResolvedValue(undefined);
    const { result } = renderHook(() => useAuth(), { wrapper });
    await waitFor(() => expect(result.current.status).toBe("unauthenticated"));

    let outcome!: string;
    await act(async () => {
      outcome = await result.current.login("secret");
    });
    expect(outcome).toBe("ok");
    expect(login).toHaveBeenCalledWith("secret");
    expect(result.current.status).toBe("authenticated");
  });

  it("a real 401 rejection returns 'invalid-credentials' and leaves status unauthenticated", async () => {
    checkAuth.mockResolvedValue({ authenticated: false });
    login.mockRejectedValue(new ApiError(401, "HTTP 401: bad password"));
    const { result } = renderHook(() => useAuth(), { wrapper });
    await waitFor(() => expect(result.current.status).toBe("unauthenticated"));

    let outcome!: string;
    await act(async () => {
      outcome = await result.current.login("wrong");
    });
    expect(outcome).toBe("invalid-credentials");
    expect(result.current.status).toBe("unauthenticated");
  });

  it("a 403 rejection also returns 'invalid-credentials'", async () => {
    checkAuth.mockResolvedValue({ authenticated: false });
    login.mockRejectedValue(new ApiError(403, "HTTP 403: forbidden"));
    const { result } = renderHook(() => useAuth(), { wrapper });
    await waitFor(() => expect(result.current.status).toBe("unauthenticated"));

    let outcome!: string;
    await act(async () => {
      outcome = await result.current.login("wrong");
    });
    expect(outcome).toBe("invalid-credentials");
  });

  it("a 429 rejection (login rate-limited) returns 'rate-limited'", async () => {
    checkAuth.mockResolvedValue({ authenticated: false });
    login.mockRejectedValue(
      new ApiError(429, "HTTP 429: too many failed login attempts"),
    );
    const { result } = renderHook(() => useAuth(), { wrapper });
    await waitFor(() => expect(result.current.status).toBe("unauthenticated"));

    let outcome!: string;
    await act(async () => {
      outcome = await result.current.login("wrong");
    });
    expect(outcome).toBe("rate-limited");
    expect(result.current.status).toBe("unauthenticated");
  });

  it("a network-level failure (fetch reject, no HTTP response) returns 'network-error'", async () => {
    checkAuth.mockResolvedValue({ authenticated: false });
    login.mockRejectedValue(new TypeError("Failed to fetch"));
    const { result } = renderHook(() => useAuth(), { wrapper });
    await waitFor(() => expect(result.current.status).toBe("unauthenticated"));

    let outcome!: string;
    await act(async () => {
      outcome = await result.current.login("secret");
    });
    expect(outcome).toBe("network-error");
    expect(result.current.status).toBe("unauthenticated");
  });

  it("a 5xx ApiError also returns 'network-error', not 'invalid-credentials'", async () => {
    checkAuth.mockResolvedValue({ authenticated: false });
    login.mockRejectedValue(new ApiError(503, "HTTP 503: Service Unavailable"));
    const { result } = renderHook(() => useAuth(), { wrapper });
    await waitFor(() => expect(result.current.status).toBe("unauthenticated"));

    let outcome!: string;
    await act(async () => {
      outcome = await result.current.login("secret");
    });
    expect(outcome).toBe("network-error");
  });

  it("logout flips status to unauthenticated", async () => {
    checkAuth.mockResolvedValue({ authenticated: true });
    logout.mockResolvedValue(undefined);
    const { result } = renderHook(() => useAuth(), { wrapper });
    await waitFor(() => expect(result.current.status).toBe("authenticated"));

    await act(async () => {
      await result.current.logout();
    });
    expect(logout).toHaveBeenCalled();
    expect(result.current.status).toBe("unauthenticated");
  });

  it("logout lands on unauthenticated even when api.logout throws", async () => {
    checkAuth.mockResolvedValue({ authenticated: true });
    logout.mockRejectedValue(new Error("boom"));
    const { result } = renderHook(() => useAuth(), { wrapper });
    await waitFor(() => expect(result.current.status).toBe("authenticated"));

    // logout()'s finally clears status, but the rejection still propagates.
    await act(async () => {
      await expect(result.current.logout()).rejects.toThrow("boom");
    });
    expect(result.current.status).toBe("unauthenticated");
  });
});

describe("session invalidation", () => {
  it("a host 401 reported through notifySessionInvalid ends the session", async () => {
    checkAuth.mockResolvedValue({ authenticated: true });
    const { result } = renderHook(() => useAuth(), { wrapper });
    await waitFor(() => expect(result.current.status).toBe("authenticated"));
    act(() => notifySessionInvalid());
    expect(result.current.status).toBe("unauthenticated");
  });
});

describe("useAuth outside provider", () => {
  it("throws a clear error", () => {
    // Silence the React error-boundary console noise for the expected throw.
    const origError = console.error;
    console.error = () => undefined;
    try {
      expect(() => renderHook(() => useAuth())).toThrow(
        /useAuth must be used inside/,
      );
    } finally {
      console.error = origError;
    }
  });
});
