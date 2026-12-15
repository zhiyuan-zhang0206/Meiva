"use client";

// Auth context — tracks session authentication state.
//
// On mount, redeems a one-time login ticket from the URL fragment (if any),
// then checks /api/auth/check. While checking, `status === "loading"`.
// Once resolved, `status` is "authenticated" or "unauthenticated".
// Call `login(password)` to authenticate; `logout()` to clear.

import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useState,
  type ReactNode,
} from "react";

import { useBrowser } from "../browser/browser-provider";
import { ApiError } from "../transport/api";
import { useApi, useFrozenChat } from "../transport/transport-context";
import {
  notifySessionInvalid,
  setSessionInvalidHandler,
} from "../transport/sse-lifecycle";

export { notifySessionInvalid, setSessionInvalidHandler };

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
  login: (username: string, password: string) => Promise<LoginResult>;
  logout: () => Promise<void>;
}

const AuthContext = createContext<AuthState | null>(null);

export function AuthProvider({ children, onSessionEnd }: { children: ReactNode; onSessionEnd?: () => void }) {
  const client = useApi();
  const frozenChat = useFrozenChat();
  const browser = useBrowser();
  const [status, setStatus] = useState<AuthStatus>("loading");

  useEffect(() => {
    setSessionInvalidHandler(() => {
      onSessionEnd?.();
      setStatus("unauthenticated");
    });
    return () => setSessionInvalidHandler(null);
  }, [onSessionEnd]);

  // Check auth on mount. A one-time login link is redeemed first; the session
  // check then decides, so a ticket the gateway refuses (or a cookie that does
  // not reach it) still lands on the login page and the password still works.
  useEffect(() => {
    let cancelled = false;
    // meiva:note
    // The redemption code loads only for a URL that carries a ticket, keeping it out of the
    // first-load bundle of every ordinary visit; the address and the rewrite come from the
    // browser port, so this provider never reads `window`.
    const location = browser.navigation.location();
    const redeemed =
      !frozenChat && location?.hash.includes("ticket=")
        ? import("./login-ticket").then((m) =>
            m.redeemTicketFromLocation({
              location,
              replaceUrl: (url) => browser.navigation.replace(url, browser.navigation.state()),
            }),
          )
        : Promise.resolve();
    redeemed
      .then(() => client.checkAuth())
      .then((res) => {
        if (!cancelled) setStatus(res.authenticated ? "authenticated" : "unauthenticated");
      })
      .catch(() => {
        if (!cancelled) setStatus("unauthenticated");
      });
    return () => {
      cancelled = true;
    };
  }, [client, browser, frozenChat]);

  const login = useCallback(
    async (username: string, password: string): Promise<LoginResult> => {
      try {
        await client.login(username, password);
        setStatus("authenticated");
        return "ok";
      } catch (e) {
        // A well-formed 401/403 means the gateway is up and evaluated the
        // credentials — that's the only case that's actually "wrong
        // password". A 429 means the gateway is up but this IP is locked out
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
    [client],
  );

  const logout = useCallback(async () => {
    try {
      await client.logout();
    } finally {
      onSessionEnd?.();
      setStatus("unauthenticated");
    }
  }, [client, onSessionEnd]);

  return (
    <AuthContext.Provider value={{ status, login, logout }}>
      {children}
    </AuthContext.Provider>
  );
}

export function useAuth(): AuthState {
  const ctx = useContext(AuthContext);
  if (!ctx) throw new Error("useAuth must be used inside <AuthProvider>");
  return ctx;
}
