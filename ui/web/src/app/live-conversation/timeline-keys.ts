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
