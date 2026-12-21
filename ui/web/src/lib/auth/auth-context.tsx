"use client";

// Auth context — tracks session authentication state.
//
// On mount, checks /api/auth/check. While checking, `status === "loading"`.
// Once resolved, `status` is "authenticated" or "unauthenticated".
// Call `login(password)` to authenticate; `logout()` to clear.

import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useRef,
  useState,
  type ReactNode,
} from "react";

import { ApiError } from "../transport/api";
import { useApi } from "../transport/transport-context";

// Bounded retry backoff while /api/auth/check fails transiently (for example
// while the host process restarts during a fleet update and the proxy returns
// 500/502/503/504 or the fetch rejects).
const CHECK_AUTH_RETRY_DELAYS_MS = [500, 1000, 1500, 2000] as const;

function isTransientAuthCheckError(error: unknown): boolean {
  if (error instanceof DOMException && error.name === "AbortError") return false;
  if (error instanceof ApiError) return error.retryable;
  return true;
}

// meiva:note
// A request that learns the session is gone (a 401 from the host) reports it here, and the
// mounted provider ends the session: the app returns to login.
const sessionInvalidSink: { handler: (() => void) | null } = { handler: null };

function setSessionInvalidHandler(handler: (() => void) | null): void {
  sessionInvalidSink.handler = handler;
}

export function notifySessionInvalid(): void {
  sessionInvalidSink.handler?.();
}

type AuthStatus = "loading" | "authenticated" | "unauthenticated";

// A failed login is either the server rejecting the credentials (401/403 —
// the ONLY case that should read as "wrong password" to the user) or the
// request never getting a real answer at all (fetch reject, timeout, CORS,
// or any non-2xx that isn't a credentials rejection — 5xx included). LoginForm
// picks its message off this instead of a bare boolean so a down backend
// can't masquerade as a bad password.
type LoginResult = "ok" | "invalid-credentials" | "rate-limited" | "network-error";

interface AuthState {
  status: AuthStatus;
  reconnecting: boolean;
  login: (password: string) => Promise<LoginResult>;
  logout: () => Promise<void>;
}

const AuthContext = createContext<AuthState | null>(null);

export function AuthProvider({ children, onSessionEnd }: { children: ReactNode; onSessionEnd?: () => void }) {
  const client = useApi();
  const [status, setStatus] = useState<AuthStatus>("loading");
  const [reconnecting, setReconnecting] = useState(false);
  const retryTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const sessionEpochRef = useRef(0);

  const clearRetryTimer = useCallback(() => {
    if (retryTimerRef.current !== null) {
      clearTimeout(retryTimerRef.current);
      retryTimerRef.current = null;
    }
  }, []);

  useEffect(() => {
    setSessionInvalidHandler(() => {
      sessionEpochRef.current += 1;
      clearRetryTimer();
      setReconnecting(false);
      onSessionEnd?.();
      setStatus("unauthenticated");
    });
    return () => setSessionInvalidHandler(null);
  }, [clearRetryTimer, onSessionEnd]);

  // Check auth on mount. Transient failures (host restart / proxy 5xx / network
  // reject) keep status at "loading" and retry with backoff instead of treating
  // the session as logged out and redirecting to /login.
  useEffect(() => {
    let cancelled = false;
    let attempt = 0;
    const epoch = sessionEpochRef.current;

    const runCheck = () => {
      client.checkAuth()
        .then((res) => {
          if (cancelled || sessionEpochRef.current !== epoch) return;
          setReconnecting(false);
          setStatus(res.authenticated ? "authenticated" : "unauthenticated");
        })
        .catch((error: unknown) => {
          if (cancelled || sessionEpochRef.current !== epoch) return;
          if (!isTransientAuthCheckError(error)) {
            setReconnecting(false);
            if (!(error instanceof DOMException && error.name === "AbortError")) {
              setStatus("unauthenticated");
            }
            return;
          }
          setReconnecting(true);
          const delay = CHECK_AUTH_RETRY_DELAYS_MS[
            Math.min(attempt, CHECK_AUTH_RETRY_DELAYS_MS.length - 1)
          ];
          attempt += 1;
          retryTimerRef.current = setTimeout(() => {
            retryTimerRef.current = null;
            runCheck();
          }, delay);
        });
    };

    runCheck();
    return () => {
      cancelled = true;
      clearRetryTimer();
    };
  }, [client, clearRetryTimer]);

  const login = useCallback(
    async (password: string): Promise<LoginResult> => {
      try {
        await client.login(password);
        sessionEpochRef.current += 1;
        clearRetryTimer();
        setReconnecting(false);
        setStatus("authenticated");
        return "ok";
      } catch (e) {
        // A well-formed 401/403 means the host is up and evaluated the
        // credentials — that's the only case that's actually "wrong
        // password". A 429 means the host is up but this IP is locked out
        // of login attempts (rate limiter) — the credential was not even
        // evaluated, so it is a wait-and-retry situation, not a credentials
        // one. Everything else (fetch reject, timeout, 5xx, ...) means the
        // request never got a real answer, which is a reachability problem.
        if (e instanceof ApiError && (e.status === 401 || e.status === 403)) {
          return "invalid-credentials";
        }
        if (e instanceof ApiError && e.status === 429) {
          return "rate-limited";
        }
        return "network-error";
      }
    },
    [clearRetryTimer, client],
  );

  const logout = useCallback(async () => {
    sessionEpochRef.current += 1;
    clearRetryTimer();
    setReconnecting(false);
    try {
      await client.logout();
    } finally {
      onSessionEnd?.();
      setStatus("unauthenticated");
    }
  }, [clearRetryTimer, client, onSessionEnd]);

  return (
    <AuthContext.Provider value={{ status, reconnecting, login, logout }}>
      {children}
    </AuthContext.Provider>
  );
}

export function useAuth(): AuthState {
  const ctx = useContext(AuthContext);
  if (!ctx) throw new Error("useAuth must be used inside <AuthProvider>");
  return ctx;
}
