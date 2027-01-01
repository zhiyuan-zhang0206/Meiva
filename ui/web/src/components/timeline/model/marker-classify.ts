import { NOTE_TAGS } from "@/lib/contracts/constants-generated";

export type NoteTag = (typeof NOTE_TAGS)[number];

const NOTE_TAG_SET: ReadonlySet<string> = new Set(NOTE_TAGS);
const ARCHIVED_TASK_NOTE = "task";
// Written by the Host when an Agent receives a runtime switch note (runtime_overrides/handoff.py).
export const HARNESS_HANDOFF_SOURCE = "harness_handoff";
// Written by the Host when a turn fails, when the Agent is not started again, and when something is
// missing here (turn_rows.py, stop_note.py, refusal_note.py, timeline_display.py).
export const FAILURE_SOURCE = "status:failed";
// What a note about something missing becomes once that is shown (timeline_display.py). The change
// feed cannot remove a row, so the note stays in the data and is hidden here.
const NOW_SHOWN_SOURCE = "now_shown";

function isNoteTag(s: string): s is NoteTag {
  return NOTE_TAG_SET.has(s);
}

export const LIFECYCLE_TAGS = [
  "lifecycle_terminate",
  "lifecycle_restart",
  "lifecycle_interrupt",
  "lifecycle_resurrect",
] as const satisfies readonly NoteTag[];

export type LifecycleTag = (typeof LIFECYCLE_TAGS)[number];

const LIFECYCLE_TAG_SET: ReadonlySet<string> = new Set(LIFECYCLE_TAGS);

function isLifecycleTag(s: string): s is LifecycleTag {
  return LIFECYCLE_TAG_SET.has(s);
}

// meiva:link ui/web/src/docs/frontend-components/timeline-view/markers.md
export const MEMORY_SOURCES: ReadonlySet<NoteTag> = new Set<NoteTag>([
  "memory",
  "agent_memory",
  "inherited_memory",
]);

export interface HarnessSwitch {
  readonly from: string;
  readonly to: string;
}

export interface ParsedHarnessSwitch extends HarnessSwitch {
  /** Details of the switch and the letter when there is one. */
  readonly rest: string;
}

const SWITCH_LINE = /^Harness switched from (\S+) to (\S+)(?= because )/u;
const RUNTIME_SWITCH_LINE = /^Runtime switched on (\S+)(?= from )/u;

export function parseHarnessSwitch(payload: string): ParsedHarnessSwitch | null {
  const cross = SWITCH_LINE.exec(payload);
  if (cross) return { from: cross[1], to: cross[2], rest: payload.slice(cross[0].length) };
  const same = RUNTIME_SWITCH_LINE.exec(payload);
  if (same) return { from: same[1], to: same[1], rest: payload.slice(same[0].length) };
  return null;
}

export type MarkerClass =
  | { readonly kind: "lifecycle"; readonly tag: LifecycleTag }
  | { readonly kind: "harness_switch"; readonly transition: HarnessSwitch | null }
  | { readonly kind: "memory" }
  | { readonly kind: "background_task" }
  | { readonly kind: "note" }
  | { readonly kind: "system_notice" }
  | { readonly kind: "error" };

// meiva:note
// Every rendered system_marker maps to a collapsible card family: background_task /
// task-notification, NoteTag families (lifecycle, memory, note), the Host's turn
// status notes, payload-typed error: / status: notices, and a plain note for every
// other source so no status or receipt dumps bare text into the timeline.
// meiva:link ui/web/src/docs/frontend-components/timeline-view/markers.md
export function classifyMarker(source: string | null, payload?: string): MarkerClass {
  if (source === "background_task" || source === "task-notification") {
    return { kind: "background_task" };
  }
  if (source === HARNESS_HANDOFF_SOURCE) {
    const parsed = parseHarnessSwitch(payload ?? "");
    return {
      kind: "harness_switch",
      transition: parsed && { from: parsed.from, to: parsed.to },
    };
  }
  // Written by the Host when a turn ends without completing (turn_rows.py).
  if (source === "status:interrupted") return { kind: "lifecycle", tag: "lifecycle_interrupt" };
  if (source === FAILURE_SOURCE) return { kind: "error" };
  if (source === ARCHIVED_TASK_NOTE) return { kind: "note" };
  if (source !== null && isNoteTag(source)) {
    if (isLifecycleTag(source)) return { kind: "lifecycle", tag: source };
    if (MEMORY_SOURCES.has(source)) return { kind: "memory" };
    return { kind: "note" };
  }
  if (payload?.startsWith("error:")) return { kind: "error" };
  if (payload?.startsWith("status:")) return { kind: "system_notice" };
  return { kind: "note" };
}

export function stripStatusPrefix(payload: string): string {
  return payload.startsWith("status:") ? payload.slice("status:".length) : payload;
}

export function isSilentEphemeralPayload(payload: string): boolean {
  return (
    payload === "compact_done" ||
    payload === "cancelled" ||
    payload === "status:Cancellation requested." ||
    payload.startsWith("compact_request:")
  );
}

// meiva:note
// Nothing the agent reads is filtered out of the timeline any more: every NoteTag
// renders, including the wake and visibility notes that used to be swallowed. Only the ephemeral
// bookkeeping payloads stay hidden - a compact that already happened, a cancelled run, a compact
// request - because those are markers of machinery, not content the agent read. A recognised
// NoteTag is never judged by its payload, so a note whose body happens to read
// like machinery still renders.
// meiva:link ui/web/src/docs/frontend-components/timeline-view/markers.md
export function isSilentMarker(source: string | null, payload: string): boolean {
  if (source === NOW_SHOWN_SOURCE) return true;
  if (
    source === ARCHIVED_TASK_NOTE ||
    source === HARNESS_HANDOFF_SOURCE ||
    (source !== null && isNoteTag(source))
  ) {
    return false;
  }
  return isSilentEphemeralPayload(payload);
}
