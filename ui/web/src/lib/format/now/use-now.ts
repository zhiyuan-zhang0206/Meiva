"use client";

import { useCallback, useMemo, useRef, useSyncExternalStore } from "react";

import { subscribeToTicker } from "./shared-ticker";

// meiva:note
// A page-level ticking clock for values derived from absolute timestamps (runtime from
// created_at, TTL remaining from expires_at, relative message stamps): one shared ticker
// per page wall clock and interval keeps every subscriber live between server polls
// without adding a polling system of its own, so cards do not each own a timer. The
// shared interval starts with its first subscriber and stops when the last unmounts, so
// an unmounted surface (a closed panel, a navigated-away page) leaves no interval running.
//
// The ticker subscription is read through `useSyncExternalStore` so server rendering has
// a deterministic snapshot instead of reading the server wall clock during render.
// `select` turns the tick timestamp into the value a component consumes; a subscription
// only re-renders when that selected value changes, not on every tick.
// meiva:link ui/web/src/lib/format/docs/time.md

/** The fixed server snapshot for `useNow`: deterministic and clock-independent. */
const SERVER_NOW_MS = 0;
const identityNowMs = (nowMs: number): number => nowMs;
const serverNowMs = (): number => SERVER_NOW_MS;

interface TickerValueState<T> {
  wallNow: () => number;
  nowMs: number | null;
  cached: { value: T } | null;
}

export function useTickerValue<T>(
  intervalMs: number,
  wallNow: () => number,
  select: (nowMs: number) => T,
  serverValue: () => T,
): T {
  const stateRef = useRef<TickerValueState<T>>({
    wallNow,
    nowMs: null,
    cached: null,
  });

  const getSnapshot = useCallback(() => {
    const state = stateRef.current;
    if (state.wallNow !== wallNow) {
      state.wallNow = wallNow;
      state.nowMs = null;
      state.cached = null;
    }
    state.nowMs ??= wallNow();
    const value = select(state.nowMs);
    const cached = state.cached;
    if (cached !== null && Object.is(cached.value, value)) return cached.value;
    state.cached = { value };
    return value;
  }, [wallNow, select]);

  const subscribe = useCallback(
    (onStoreChange: () => void) =>
      subscribeToTicker(intervalMs, wallNow, (nowMs) => {
        const state = stateRef.current;
        state.nowMs = nowMs;
        const value = select(nowMs);
        const cached = state.cached;
        if (cached !== null && Object.is(cached.value, value)) return;
        state.cached = { value };
        onStoreChange();
      }),
    [intervalMs, wallNow, select],
  );

  const getServerSnapshot = useCallback(() => serverValue(), [serverValue]);
  return useSyncExternalStore(subscribe, getSnapshot, getServerSnapshot);
}

export function useNow(intervalMs: number, wallNow: () => number): Date {
  const nowMs = useTickerValue(
    intervalMs,
    wallNow,
    identityNowMs,
    serverNowMs,
  );
  return useMemo(() => new Date(nowMs), [nowMs]);
}
