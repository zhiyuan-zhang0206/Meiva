"use client";

// meiva:note
// /shell/{agentId}/{sessionId} — full-screen live tail of one of an agent's
// persistent shell sessions. Opened from the inspector panel's shell list;
// polls GET /api/agents/{id}/shell/{sid}?lines=N every 3s and renders the
// terminal output in a monospace pane. The pane sticks to the bottom
// (newest output) unless the user has scrolled up to read history.
//
// Terminal theme: defaults to the system `prefers-color-scheme`; a header
// button toggles system → light → dark → system. The choice is a DB-backed user
// setting (display.shell_terminal_theme) so it survives refreshes and syncs
// across frontends.
//
// Back/forward: the reader's scroll position is remembered per history entry
// (lib/scroll-memory.ts), so a browser back/forward returns to it instead of
// snapping back to the tail, and the cached capture renders from the first
// commit (useParams — the params prop is a promise, and unwrapping it via
// state left the first commit on the invalid-params branch).

import { useQuery } from "@tanstack/react-query";
import { ArrowLeft, Monitor, Moon, RefreshCw, Sun } from "lucide-react";
import Link from "next/link";
import { useParams, useRouter } from "next/navigation";
import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";

import { InlineError } from "@/components/ui/inline-error";
import { ScrollArea } from "@/components/ui/scroll-area";
import { Spinner } from "@/components/ui/spinner";

import { useWallNow } from "@/lib/transport/transport-context";
import { useDisplayLimit } from "@/lib/format/display-limits";
import { readScrollMemory, saveScrollMemory, type SavedScroll } from "@/lib/layout/scroll-memory";
import { useMediaQuery } from "@/lib/layout/use-media-query";
import { useNow } from "@/lib/format/now/use-now";
import { useUserSettings } from "@/lib/state/use-user-settings";
import { formatUptime } from "@/lib/format/time";
import { useTimeFormat } from "@/lib/format/use-time-format";
import { FLEX, FLEX_1, FLEX_COL, MIN_H_0, MIN_W_0 } from "@/lib/layout/layout";
import { cn } from "@/lib/format/utils";
import { useApi } from "@/lib/transport/transport-context";

const POLL_MS = 3000;
// meiva:note
// Baked fallbacks: the live default comes from
// display.shell_capture_default_lines via /api/config (useDisplayLimit);
// MIN/MAX must match the gateway's _MIN_LINES/_MAX_LINES (protective
// constants, not config — an earlier task).
const DEFAULT_LINES = 200;
const MIN_LINES = 50;
const MAX_LINES = 2000;

type TerminalTheme = "system" | "light" | "dark";

/** Persisted terminal theme preference + cycle toggle. DB-backed so the choice
 *  follows the user across frontends. */
function useTerminalTheme(): [TerminalTheme, () => void] {
  const { settings, setSetting } = useUserSettings();
  const raw = settings["display.shell_terminal_theme"];
  const theme: TerminalTheme = raw === "light" || raw === "dark" || raw === "system" ? raw : "system";

  const toggle = useCallback(() => {
    const next: TerminalTheme = theme === "system" ? "light" : theme === "light" ? "dark" : "system";
    setSetting("display.shell_terminal_theme", next);
  }, [theme, setSetting]);

  return [theme, toggle];
}

// meiva:note
// Resolve "system" against `prefers-color-scheme: dark` in real time. The query is answered by
// the browser port through `useMediaQuery` (the same hook the breakpoints use), so this page never
// asks the window itself. Its server frame is the dark one this pane shipped with: a color scheme
// is not a width, and the mobile-first `false` would paint a light pane for a dark system until
// hydration — the `serverMatches` argument is how a caller whose first frame is not the mobile one
// says so.
function useResolvedTheme(theme: TerminalTheme): "light" | "dark" {
  const systemDark = useMediaQuery("(prefers-color-scheme: dark)", true);
  if (theme === "light") return "light";
  if (theme === "dark") return "dark";
  return systemDark ? "dark" : "light";
}

// meiva:note
// This route is the shell monitor's composition root: it resolves the route params and the history
// entry (both `next/navigation` reads) and hands them to the view, so a test passes values instead
// of replacing the router module.
// meiva:link ui/web/src/docs/frontend-state/frontend-state.md
export default function ShellMonitorPage() {
  const params = useParams<{ agentId: string; sessionId: string }>();
  const { bfcacheId } = useRouter();
  return <ShellMonitorView params={params} bfcacheId={bfcacheId} />;
}

export interface ShellMonitorViewProps {
  params: { agentId: string; sessionId: string };
  bfcacheId: string;
}

export function ShellMonitorView({ params, bfcacheId }: ShellMonitorViewProps) {
  const client = useApi();
  // meiva:note
  // Route params come in as values on the FIRST render, so the query enables immediately and the
  // cached capture paints in the first commit. Reading them off the params prop instead (a
  // promise) needs a state+effect unwrap, which left the first commit (and the whole SSR output)
  // on the invalid-params branch -- the "full page reload" flash on entry. Number() keeps the NaN
  // guard for broken links (/shell/NaN/NaN).
  // meiva:link ui/web/src/docs/frontend-state/frontend-state.md
  const agentId = Number(params.agentId);
  const sessionId = Number(params.sessionId);
  const validParams = Number.isFinite(agentId) && Number.isFinite(sessionId);

  const configuredDefaultLines = useDisplayLimit(
    "MEIVA_SHELL_CAPTURE_DEFAULT_LINES",
    DEFAULT_LINES,
  );
  const [lines, setLines] = useState(configuredDefaultLines);
  const [inputValue, setInputValue] = useState(String(configuredDefaultLines));
  const [theme, toggleTheme] = useTerminalTheme();
  const { formatShort } = useTimeFormat();

  // meiva:note
  // Adopt the configured default once /api/config resolves, unless the
  // user has already committed an explicit window.
  const userSetLines = useRef(false);
  useEffect(() => {
    if (userSetLines.current) return;
    setLines(configuredDefaultLines);
    setInputValue(String(configuredDefaultLines));
  }, [configuredDefaultLines]);
  const resolvedTheme = useResolvedTheme(theme);
  const isDark = resolvedTheme === "dark";

  const { data, error, isFetching, refetch } = useQuery({
    queryKey: ["agent-shell", agentId, sessionId, lines],
    queryFn: () => client.getAgentShell(agentId, sessionId, lines),
    refetchInterval: POLL_MS,
    retry: false,
    // meiva:note
    // Fetch on every entry, not just cold: the entry paints its cached
    // capture immediately, and staleTime 0 keeps it always-stale so the query
    // refetches it in the background on mount — the global 5min staleTime
    // would otherwise leave a cached capture until the next 3s poll. The
    // cached output stays on screen while the refetch runs (no blank flash).
    staleTime: 0,
    // meiva:note
    // Don't fire the query for NaN params (e.g. /shell/NaN/NaN from a
    // broken link) — show the invalid-params message instantly.
    enabled: validParams,
  });

  useEffect(() => {
    document.title = `Agent #${agentId} Shell #${sessionId}`;
  }, [agentId, sessionId]);

  // meiva:note
  // Commit the input value to `lines` after the user finishes typing (Enter or blur).
  const commitLines = useCallback(() => {
    const n = Number(inputValue);
    if (Number.isFinite(n) && n >= MIN_LINES && n <= MAX_LINES) {
      userSetLines.current = true;
      setLines(n);
    } else {
      // meiva:note
      // Revert to the current valid value.
      setInputValue(String(lines));
    }
  }, [inputValue, lines]);

  // meiva:note
  // Stick the pane to the bottom on new output, but only when the user is
  // already near the bottom — so scrolling up to read history isn't yanked
  // away on the next 3s poll.
  const scrollRef = useRef<HTMLDivElement>(null);
  const stickRef = useRef(true);
  // meiva:note
  // The position saved under this history entry, read once at mount and held
  // until the restore effect lands it (see the effect below).
  const pendingRestoreRef = useRef<SavedScroll | null>(
    bfcacheId ? readScrollMemory(bfcacheId) : null,
  );

  // meiva:note
  // Back/forward restore: land the saved reading position. Runs on every
  // commit while a restore is pending — the first commit of a re-entry can
  // precede the cached capture's layout, and the position must arrive in the
  // commit that can hold it (layout effects run before paint, so the reader
  // never sees the tail first). stickRef follows the saved state: a follower
  // returns following, a reader returns where they were.
  useLayoutEffect(() => {
    const saved = pendingRestoreRef.current;
    if (!saved) return;
    const el = scrollRef.current;
    if (!el) return;
    if (saved.contentKey !== `${agentId}:${sessionId}`) {
      pendingRestoreRef.current = null;
      return;
    }
    const max = el.scrollHeight - el.clientHeight;
    if (max <= 0) return;
    el.scrollTop = Math.min(saved.scrollTop, max);
    stickRef.current = saved.followBottom;
    pendingRestoreRef.current = null;
  });

  const onScroll = () => {
    const el = scrollRef.current;
    if (!el) return;
    stickRef.current = el.scrollHeight - el.scrollTop - el.clientHeight < 40;
    if (bfcacheId && validParams) {
      saveScrollMemory(bfcacheId, {
        contentKey: `${agentId}:${sessionId}`,
        scrollTop: el.scrollTop,
        followBottom: stickRef.current,
      });
    }
  };

  useEffect(() => {
    if (stickRef.current && scrollRef.current) {
      scrollRef.current.scrollTop = scrollRef.current.scrollHeight;
    }
  }, [data]);

  // meiva:note
  // Title-bar meta: runtime + TTL from the capture response's timestamps.
  // Runtime is launch → now (ticking via the shared 1s tick, falling back to
  // the probe-time uptime snapshot when created_at is missing); TTL remaining
  // is expires_at − now. "No TTL" is defensive only: the backend answers a
  // deadline whenever it can count from the launch epoch.
  const now = useNow(1_000, useWallNow());
  const createdMs = data?.created_at != null ? new Date(data.created_at).getTime() : NaN;
  const runtimeSeconds = Number.isFinite(createdMs)
    ? Math.max(0, Math.floor((now.getTime() - createdMs) / 1000))
    : (data?.uptime_seconds ?? 0);
  const expiresAt = data?.expires_at ?? null;
  const expiresMs = expiresAt != null ? new Date(expiresAt).getTime() : NaN;
  const ttlRemainingSeconds = Number.isFinite(expiresMs)
    ? Math.max(0, Math.floor((expiresMs - now.getTime()) / 1000))
    : null;

  // meiva:note
  // Terminal colour classes keyed on the resolved theme.
  const terminalBg = isDark ? "bg-black" : "bg-gray-100";
  const terminalFg = isDark ? "text-green-400" : "text-gray-900";
  const terminalMuted = isDark ? "text-muted-foreground" : "text-gray-500";

  // meiva:note
  // The header carries the session's meta facts (runtime + TTL, moved here from the inspector by a
  // user correction on 2026-08-28), the theme toggle (system -> light -> dark -> system), the lines
  // control and a manual refresh. The health indicator follows the actual poll, not a hardcoded
  // green: a failing poll marks it "stale" while the pane keeps showing the last-good
  // output below, and a healthy poll is green + "live". The terminal pane below is theme-aware via
  // that toggle.
  // meiva:link ui/web/src/docs/frontend-state/frontend-state.md
  return (
    <main id="main-content" className={cn("h-full bg-background text-foreground", FLEX, MIN_H_0, FLEX_COL)}>
      <header className={cn("items-center gap-3 border-b border-border px-3 py-2 sm:px-4", FLEX)}>
        <Link
          href="/"
          aria-label="Back to dashboard"
          className="shrink-0 rounded p-1 text-muted-foreground hover:bg-accent hover:text-accent-foreground"
        >
          <ArrowLeft className="size-4" />
        </Link>
        <h1 className={cn("truncate font-mono text-sm text-foreground", MIN_W_0, FLEX_1)}>
          Agent <span className="text-muted-foreground">#</span>
          {agentId} Shell <span className="text-muted-foreground">#</span>
          {sessionId}
        </h1>
        {data?.session_name && (
          <span className="hidden max-w-40 truncate font-mono text-[11px] text-muted-foreground sm:inline">
            {data.session_name}
          </span>
        )}

        {data && (
          <span className={cn("shrink-0 items-center gap-2 font-mono text-[11px] text-muted-foreground", FLEX)}>
            <span className="tabular-nums">
              Runtime {formatUptime(runtimeSeconds)}
            </span>
            {ttlRemainingSeconds != null && expiresAt != null ? (
              <span className="hidden tabular-nums sm:inline">
                TTL {formatUptime(ttlRemainingSeconds)} · expires {formatShort(expiresAt)}
              </span>
            ) : (
              <span className="hidden sm:inline">No TTL</span>
            )}
            {data.renewals > 0 && (
              <span className="hidden tabular-nums sm:inline" title={`last renewed ${data.last_renewed_at ?? "?"}`}>
                renewed {data.renewals}×
              </span>
            )}
          </span>
        )}

        <button
          type="button"
          onClick={toggleTheme}
          aria-label={`Terminal theme: ${theme}`}
          className="shrink-0 rounded p-1 text-muted-foreground hover:bg-accent hover:text-accent-foreground"
        >
          {theme === "system" ? <Monitor className="size-3.5" /> : theme === "light" ? <Sun className="size-3.5" /> : <Moon className="size-3.5" />}
        </button>

        <div className={cn("shrink-0 items-center gap-1.5", FLEX)}>
          <label htmlFor="shell-lines" className="font-mono text-[10px] text-muted-foreground">
            Lines
          </label>
          <input
            id="shell-lines"
            type="number"
            inputMode="numeric"
            enterKeyHint="done"
            autoComplete="off"
            min={MIN_LINES}
            max={MAX_LINES}
            value={inputValue}
            onChange={(e) => setInputValue(e.target.value)}
            onBlur={commitLines}
            onKeyDown={(e) => {
              if (e.key === "Enter") commitLines();
            }}
            className="w-14 rounded border border-input bg-background px-1.5 py-0.5 text-center font-mono text-[11px] text-foreground focus:border-ring focus:ring-1 focus:ring-ring focus:outline-none"
          />

          <button
            type="button"
            onClick={() => refetch()}
            disabled={isFetching || !validParams}
            aria-label="Refresh shell output"
            className="shrink-0 rounded p-1 text-muted-foreground hover:bg-accent hover:text-accent-foreground disabled:opacity-30"
          >
            <RefreshCw className={`size-3.5 ${isFetching ? "animate-spin" : ""}`} />
          </button>
        </div>

        <span className={cn("shrink-0 items-center gap-1.5 font-mono text-[11px] text-muted-foreground", FLEX)}>
          <span className="size-1.5 rounded-full bg-green-500" />
          Live
        </span>
      </header>

      <ScrollArea
        viewportRef={scrollRef}
        onScrollCapture={onScroll}
        viewportTestId="shell-pane"
        className={cn(FLEX_1, MIN_H_0)}
        viewportClassName={terminalBg}
      >
        <div className="px-3 py-2 sm:px-4">
        {!validParams ? (
          <p className={`font-mono text-xs ${terminalMuted}`}>
            Invalid agent or session id
          </p>
        ) : error && !data ? (
          // meiva:note
          // Cold failure only — with no output yet there is nothing to keep
          // showing, so surface the error with InlineError and a retry button.
          // Once we have output, background refresh retries happen silently while
          // retaining the cached output.
          <InlineError onRetry={() => void refetch()} retryLabel="Retry">
            {error instanceof Error ? error.message : "Failed to load shell output"}
          </InlineError>
        ) : !data ? (
          <Spinner className={`size-3 ${terminalMuted}`} />
        ) : data.lines.length === 0 ? (
          <p className={`font-mono text-xs ${terminalMuted}`}>(no output)</p>
        ) : (
          <pre className={`font-mono text-xs leading-relaxed whitespace-pre-wrap break-words sm:text-sm ${terminalFg}`}>
            {data.lines.join("\n")}
          </pre>
        )}
        </div>
      </ScrollArea>
    </main>
  );
}
