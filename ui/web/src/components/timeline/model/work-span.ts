// meiva:note
// When a work block began and ended, from the Host's times alone, so every page shows the same
// number. It begins when the message that started its first work was submitted (the first of those
// read together), or, when it goes on after a reply of the same turn, as that reply was complete.
// It ends when the next reply began to appear, or with its last item. Nothing in between is
// subtracted.
// meiva:link docs/decisions/frontend/ui/2026-12-24-work-timer-from-submission.md

import type { BackendTimelineItem } from "@/lib/contracts/types";
import { isEphemeralMarkerId } from "@/lib/fold";

import { FAILURE_SOURCE, HARNESS_HANDOFF_SOURCE } from "./marker-classify";
import { parseServerTimestampMs } from "./reasoning-clock";

export interface WorkSpan {
  readonly startMs: number | null;
  readonly endMs: number | null;
}

// A step's `created_at` is when its row was written, which says nothing of when it ran.
const writtenMs = (item: BackendTimelineItem): number | null =>
  item.kind === "reasoning" || item.kind === "tool_call" || item.kind === "tool_call_output"
    ? null : parseServerTimestampMs(item.created_at);

/** A message the Host holds has no `started_at`: its `created_at` is when it was submitted. */
const beganMs = (item: BackendTimelineItem): number | null =>
  parseServerTimestampMs(item.started_at) ?? writtenMs(item);

/** A reply has no `ended_at`: its `created_at` is when it was complete. */
const overMs = (item: BackendTimelineItem): number | null =>
  parseServerTimestampMs(item.ended_at) ?? writtenMs(item) ?? parseServerTimestampMs(item.started_at);

/** Standing context is stamped when it was written, which can be long before any work. */
function isTimed(item: BackendTimelineItem): boolean {
  if (isEphemeralMarkerId(item.item_id)) return false;
  return item.kind !== "system_note" ||
    (item.show_timestamp && item.source !== HARNESS_HANDOFF_SOURCE && item.source !== FAILURE_SOURCE);
}

const isMessage = (item: BackendTimelineItem): boolean =>
  item.kind === "user_message" || item.inbound_id !== null;

/** Of the messages that stand first, the one that started the work: one read before the next was
 * submitted had its own turn, or none. */
function startingMessage(items: readonly BackendTimelineItem[]): BackendTimelineItem {
  let starting = items[0];
  for (let i = 1; i < items.length && isMessage(items[i]); i += 1) {
    const readMs = parseServerTimestampMs(items[i - 1].ended_at);
    if (readMs !== null && readMs <= (beganMs(items[i]) ?? 0)) starting = items[i];
  }
  return starting;
}

export function workSpan({ above, work, before, answer }: {
  /** The messages directly above the work. */
  readonly above: readonly BackendTimelineItem[];
  readonly work: readonly BackendTimelineItem[];
  /** The reply directly above, when no message stands between. */
  readonly before: BackendTimelineItem | null;
  /** The reply directly below. */
  readonly answer: BackendTimelineItem | null;
}): WorkSpan {
  const timed = [...above, ...work].filter((item) => isTimed(item) && beganMs(item) !== null);
  const first = timed.at(0);
  let startMs: number | null = null;
  if (first && isMessage(first)) startMs = beganMs(startingMessage(timed));
  else if (first) startMs = before?.turn_id && first.turn_id === before.turn_id ? overMs(before) : beganMs(first);
  if (answer) return { startMs, endMs: beganMs(answer) };
  const ends = work.filter(isTimed).map(overMs).filter((ms) => ms !== null);
  return { startMs, endMs: ends.length > 0 ? Math.max(...ends) : null };
}
