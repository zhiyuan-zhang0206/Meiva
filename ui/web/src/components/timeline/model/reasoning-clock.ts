// Pure server-timestamp clock helpers and the shared 100ms ticker for live
// timeline items and work-block headers. All timestamps come from the server
// (`started_at` / `ended_at` in RFC 3339 UTC); "now" is the local wall clock
// shifted once by the offset computed from `TimelinePage.server_now`.

import { createContext, useContext, useEffect, useState } from "react";

import type { BackendTimelineItem } from "@/lib/contracts/types";
import { useWallNow } from "@/lib/transport/transport-context";

export function parseServerTimestampMs(iso: string | null | undefined): number | null {
  if (!iso) return null;
  const ms = Date.parse(iso);
  return Number.isFinite(ms) && ms > 0 ? ms : null;
}

const warnedDoneWithoutEndedAt = new Set<string>();

export function resetClockWarningsForTest(): void {
  warnedDoneWithoutEndedAt.clear();
}

export function itemStartedAtMs(item: BackendTimelineItem): number | null {
  return parseServerTimestampMs(item.started_at);
}

function itemEndedAtMs(item: BackendTimelineItem): number | null {
  return parseServerTimestampMs(item.ended_at);
}

export function itemDurationMs(item: BackendTimelineItem): number | null {
  const start = itemStartedAtMs(item);
  const end = itemEndedAtMs(item);
  if (
    start !== null &&
    end === null &&
    !item.partial &&
    !item.interrupted &&
    (item.kind === "agent_reasoning" || item.kind === "agent_code" || item.kind === "code_output")
  ) {
    if (!warnedDoneWithoutEndedAt.has(item.item_id)) {
      warnedDoneWithoutEndedAt.add(item.item_id);
      console.warn("[timeline] completed work item missing ended_at", {
        item_id: item.item_id,
        kind: item.kind,
      });
    }
    return null;
  }
  if (start === null || end === null || end < start) return null;
  return end - start;
}

function isLiveTimedItem(item: BackendTimelineItem): boolean {
  return Boolean(item.partial) && !item.interrupted && itemStartedAtMs(item) !== null;
}

export function isLiveReasoning(item: BackendTimelineItem): boolean {
  return item.kind === "agent_reasoning" && isLiveTimedItem(item);
}

export function isLiveCode(item: BackendTimelineItem): boolean {
  return item.kind === "agent_code" && isLiveTimedItem(item);
}

export function isLiveExecution(item: BackendTimelineItem): boolean {
  return item.kind === "code_output" && isLiveTimedItem(item);
}

const LIVE_CLOCK_INTERVAL_MS = 100;

// meiva:note
// One shared 100ms ticker for every live timeline clock (block chips, the
// turn header, the compacting block). Each tick hands the same timestamp to
// every subscriber inside one timer task, so React batches all live clocks
// into a single render pass instead of one per independently phased
// interval. The interval exists only while at least one clock is live.
//
// The ticker reads the wall clock the page provides (`useWallNow`), one ticker per clock function:
// every clock of a page shares the one the root hands down, and a test that provides its own gets
// a ticker of its own.
interface Ticker {
  listeners: Set<(now: number) => void>;
  id: ReturnType<typeof setInterval> | null;
}
const tickers = new Map<() => number, Ticker>();

function subscribeTick(wallNow: () => number, listener: (now: number) => void): () => void {
  let ticker = tickers.get(wallNow);
  if (ticker === undefined) {
    ticker = { listeners: new Set(), id: null };
    tickers.set(wallNow, ticker);
  }
  const owned = ticker;
  owned.listeners.add(listener);
  owned.id ??= setInterval(() => {
    const now = wallNow();
    for (const notify of owned.listeners) notify(now);
  }, LIVE_CLOCK_INTERVAL_MS);
  return () => {
    owned.listeners.delete(listener);
    if (owned.listeners.size === 0 && owned.id !== null) {
      clearInterval(owned.id);
      owned.id = null;
      tickers.delete(wallNow);
    }
  };
}

// meiva:note
// Number of live clocks currently subscribed to the shared tickers.
export function liveClockSubscriberCount(): number {
  let count = 0;
  for (const ticker of tickers.values()) count += ticker.listeners.size;
  return count;
}

// Whether the agent is busy. TimelineView provides it; a clock outside a busy
// agent never ticks, so a block whose live stamp outlived a missed turn-end
// event freezes instead of re-rendering 10x/s on an idle page. The default
// (no provider) leaves gating to the caller's own `active` flag.
export const LiveClockGate = createContext(true);

// Offset (in ms) added to the browser's wall clock to project into server time:
// computed once from `Date.parse(page.server_now) - localWallNow`.
export const ServerClockOffset = createContext(0);

// Re-render on the shared ticker while `active` (and the agent is busy), so a
// live clock ticks in server time (`wallNow() + serverClockOffset`); idle
// callers pass false and never subscribe.
export function useNow(active: boolean): number {
  const gate = useContext(LiveClockGate);
  const offsetMs = useContext(ServerClockOffset);
  const wallNow = useWallNow();
  const ticking = active && gate;
  const [localNow, setLocalNow] = useState(() => wallNow());
  useEffect(() => {
    if (!ticking) return;
    return subscribeTick(wallNow, setLocalNow);
  }, [ticking, wallNow]);
  const currentLocal = ticking ? Math.max(localNow, wallNow()) : localNow;
  return currentLocal + offsetMs;
}
