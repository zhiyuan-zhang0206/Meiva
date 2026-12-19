import type { LiveCliTurn, LiveInboxTurn, LiveTurn } from "@/lib/transport/host/live-wire";

export function isCliTurn(entry: LiveTurn): entry is LiveCliTurn {
  return entry.entry_kind === "cli_turn";
}

export function isInboxTurn(entry: LiveTurn): entry is LiveInboxTurn {
  return !isCliTurn(entry);
}

function managedTimelineKey(key: string): readonly [bigint, bigint, bigint] | null {
  if (key.startsWith("inbox:")) {
    const raw = key.slice("inbox:".length);
    return /^[1-9][0-9]*$/.test(raw) ? [BigInt(raw), BigInt(0), BigInt(0)] : null;
  }
  if (key.startsWith("cli:")) {
    const parts = key.split(":");
    if (parts.length !== 3) return null;
    const [, anchor = "", publication = ""] = parts;
    if (!/^(0|[1-9][0-9]*)$/.test(anchor) || !/^[1-9][0-9]*$/.test(publication)) return null;
    return [BigInt(anchor), BigInt(1), BigInt(publication)];
  }
  return null;
}

export function compareTimelineKeys(left: string, right: string): number | null {
  const a = managedTimelineKey(left);
  const b = managedTimelineKey(right);
  if (a === null || b === null) return null;
  if (a[0] !== b[0]) return a[0] < b[0] ? -1 : 1;
  if (a[1] !== b[1]) return a[1] < b[1] ? -1 : 1;
  if (a[2] !== b[2]) return a[2] < b[2] ? -1 : 1;
  return 0;
}
