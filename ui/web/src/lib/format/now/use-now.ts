"use client";

import { useEffect, useState } from "react";

// meiva:note
// A page-level ticking clock for values derived from absolute timestamps (runtime from
// created_at, TTL remaining from expires_at, relative message stamps): one lightweight interval
// per page wall clock and interval keeps every subscriber live between server polls without
// adding a polling system of its own, so cards do not each own a timer. The shared interval
// starts with its first subscriber and stops when the last unmounts, so an unmounted surface (a
// closed panel, a navigated-away page) leaves no interval running.
//
// Every tick reads the wall clock it is given, never the previous tick plus the interval: a
// browser throttles `setInterval` in a background tab, and a clock that adds one interval per
// tick falls behind real time for good.

interface SharedTicker {
  listeners: Set<(now: number) => void>;
  id: ReturnType<typeof setInterval> | null;
}

const tickers = new Map<number, Map<() => number, SharedTicker>>();

function subscribe(
  intervalMs: number,
  wallNow: () => number,
  listener: (now: number) => void,
): () => void {
  let byWall = tickers.get(intervalMs);
  if (byWall === undefined) {
    byWall = new Map();
    tickers.set(intervalMs, byWall);
  }
  let ticker = byWall.get(wallNow);
  if (ticker === undefined) {
    ticker = { listeners: new Set(), id: null };
    byWall.set(wallNow, ticker);
  }
  const owned = ticker;
  owned.listeners.add(listener);
  owned.id ??= setInterval(() => {
    const now = wallNow();
    for (const notify of owned.listeners) notify(now);
  }, intervalMs);
  return () => {
    owned.listeners.delete(listener);
    if (owned.listeners.size > 0) return;
    if (owned.id !== null) clearInterval(owned.id);
    owned.id = null;
    byWall.delete(wallNow);
    if (byWall.size === 0) tickers.delete(intervalMs);
  };
}

export function useNow(intervalMs: number, wallNow: () => number): Date {
  const [now, setNow] = useState(() => new Date(wallNow()));
  useEffect(() => {
    return subscribe(intervalMs, wallNow, (value) => {
      setNow((previous) => (previous.getTime() === value ? previous : new Date(value)));
    });
  }, [intervalMs, wallNow]);
  return now;
}
