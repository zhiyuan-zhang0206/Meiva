import type { BackendTimelineItem, CompactFinishedEvent, CompactStartedEvent } from "../contracts/types";

export interface LiveCompact {
  compactId: string;
  startedAt: string | null;
  mode: "request" | "auto" | null;
  status: "success" | "failure" | "replaced" | null;
  finishedAt: string | null;
}

export function applyLiveCompactEvent(
  current: LiveCompact | null,
  ev: CompactStartedEvent | CompactFinishedEvent,
): LiveCompact | null {
  if (ev.role === "compact_started") {
    return {
      compactId: ev.compact_id,
      startedAt: ev.started_at,
      mode: ev.mode,
      status: null,
      finishedAt: null,
    };
  }
  if (current !== null && current.compactId !== ev.compact_id) {
    return current;
  }
  return {
    compactId: ev.compact_id,
    startedAt: current?.startedAt ?? null,
    mode: current?.mode ?? null,
    status: ev.status,
    finishedAt: ev.finished_at,
  };
}

export function retireLiveCompact(
  live: LiveCompact | null,
  items: readonly BackendTimelineItem[],
): LiveCompact | null {
  if (live === null) return live;
  return items.some((it) => it.compact_id === live.compactId) ? null : live;
}
