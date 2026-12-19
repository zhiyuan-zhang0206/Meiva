// meiva:note
// One shared page-clock ticker owner for every wall-clock subscription. Tickers
// are keyed by interval and wall clock function: subscribers with the same pair
// ride one interval, each tick reads the wall clock once, and every listener
// receives that same timestamp inside one timer task, so React batches a tick
// into one render pass. The interval starts with its first subscriber and stops
// when the last unmounts, leaving no timer behind on an idle or closed surface.
// Every tick reads the wall clock it is given, never the previous tick plus the
// interval: a browser throttles `setInterval` in a background tab, and a clock
// that adds one interval per tick falls behind real time for good.
// meiva:link ui/web/src/lib/format/docs/time.md
export type TickerListener = (nowMs: number) => void;

interface SharedTicker {
  listeners: Set<TickerListener>;
  id: ReturnType<typeof setInterval> | null;
}

const tickers = new Map<number, Map<() => number, SharedTicker>>();

export function subscribeToTicker(
  intervalMs: number,
  wallNow: () => number,
  listener: TickerListener,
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
    if (!owned.listeners.delete(listener)) return;
    if (owned.listeners.size > 0) return;
    if (owned.id !== null) clearInterval(owned.id);
    owned.id = null;
    if (byWall.get(wallNow) === owned) byWall.delete(wallNow);
    if (byWall.size === 0) tickers.delete(intervalMs);
  };
}
