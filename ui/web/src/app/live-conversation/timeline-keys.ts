import type { LiveCliTurn, LiveInboxTurn, LiveTurn } from "@/lib/transport/host/live-wire";

export function isCliTurn(entry: LiveTurn): entry is LiveCliTurn {
  return entry.entry_kind === "cli_turn";
}

export function isInboxTurn(entry: LiveTurn): entry is LiveInboxTurn {
  return !isCliTurn(entry);
}

export function timelineSeq(entry: LiveTurn): bigint | null {
  const seq = entry.timeline_seq;
  return seq == null ? null : BigInt(seq);
}

const LIVE_WORK_SEPARATOR = ":work:";

export function liveWorkItemId(origin: string, rawItemId: string): string {
  return `${origin}${LIVE_WORK_SEPARATOR}${rawItemId}`;
}

export function rawLiveWorkItemId(itemId: string): string | null {
  if (!itemId.startsWith("host-live:") && !itemId.startsWith("host-attached:")) return null;
  const idx = itemId.indexOf(LIVE_WORK_SEPARATOR);
  return idx === -1 ? null : itemId.slice(idx + LIVE_WORK_SEPARATOR.length);
}
