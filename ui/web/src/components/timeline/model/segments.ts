import type { CompactTransitionBuffer } from "@/lib/layout/compact-transition";
import { parseItemIdParts } from "@/lib/timeline/timeline";
import type { BackendTimelineItem } from "@/lib/contracts/types";

import {
  classifyItem,
  isSilentTimelineItem,
  summarizeTurn,
  type MarkdownMetadataClassifier,
  type TurnSummary,
} from "./runs";
import { isLiveExecution, parseServerTimestampMs } from "./reasoning-clock";

export interface RankedTimelineItem {
  readonly item: BackendTimelineItem;
  readonly source: "buffer" | "canonical";
  readonly rank: number;
  readonly index: number;
}

export type RankedTimelineGroup =
  | {
      readonly kind: "single";
      readonly member: RankedTimelineItem;
      readonly slot?: RankedTimelineItem;
      readonly held?: true;
    }
  | {
      readonly kind: "turn";
      readonly members: readonly RankedTimelineItem[];
      readonly hasDetails: boolean;
      readonly summary: TurnSummary;
      readonly prompt: RankedTimelineItem | null;
    };

function workSegmentTiming(summary: TurnSummary, after: number | null, before: number | null): TurnSummary {
  if (after === null && before === null) return summary;
  return { ...summary, startedAtMs: after ?? summary.startedAtMs, endedAtMs: before ?? summary.endedAtMs };
}

function isWorkPlaceholder(item: BackendTimelineItem): boolean {
  if (item.llmWaiting) return true;
  if (item.payload.trim() !== "" || item.images?.length || item.files?.length) return false;
  switch (item.kind) {
    case "agent_reasoning":
      return true;
    case "agent_code":
      return !item.source;
    case "code_output":
      return item.execPending === true;
    default:
      return false;
  }
}

const isPickedUpMessage = (item: BackendTimelineItem) => item.kind === "inbound_chat" && Boolean(item.runtimePickup);

// meiva:link ui/web/src/docs/frontend-components/timeline-view/deep-collapse.md
function isSettled(item: BackendTimelineItem): boolean {
  return item.runtimeTurnBoundary === "turn_ended" ||
    (item.kind === "agent_chat" && item.partial !== true && classifyItem(item) === "primary");
}

function liveWorkSince(
  ranked: readonly RankedTimelineItem[],
  last: number,
  visible: (item: BackendTimelineItem) => boolean,
): number {
  let since = Infinity;
  for (let i = last; i >= 0; i -= 1) {
    const { item } = ranked[i];
    if (!visible(item)) continue;
    const live = Boolean(item.runtimeTurnBoundary) || classifyItem(item) === "secondary" ||
      (item.kind === "agent_chat" && item.partial === true);
    if (!live) break;
    since = Math.min(since, parseServerTimestampMs(item.started_at) ?? Infinity);
  }
  return since;
}

function heldPickupStart(
  ranked: readonly RankedTimelineItem[],
  liveSinceMs: number | null,
  isMetadataOnly?: MarkdownMetadataClassifier,
): number {
  const visible = (item: BackendTimelineItem) =>
    Boolean(item.runtimeTurnBoundary) || !isSilentTimelineItem(item, isMetadataOnly);
  let first = ranked.length;
  let last = ranked.length - 1;
  for (; last >= 0; last -= 1) {
    const { item } = ranked[last];
    if (!visible(item)) continue;
    if (!isPickedUpMessage(item)) break;
    first = last;
  }
  if (first === ranked.length) return ranked.length;
  const settledBy = last >= 0 ? ranked[last].item : null;
  const quiet = settledBy === null || isSettled(settledBy);
  let since: number;
  if (quiet) {
    const settledAt = settledBy === null
      ? -Infinity
      : parseServerTimestampMs(settledBy.ended_at) ?? parseServerTimestampMs(settledBy.started_at) ?? Infinity;
    if (liveSinceMs === null || !(settledAt < liveSinceMs)) return ranked.length;
    since = liveSinceMs;
  } else {
    since = Math.min(liveSinceMs ?? Infinity, liveWorkSince(ranked, last, visible));
  }
  let start = first;
  while (start < ranked.length &&
    !((parseServerTimestampMs(ranked[start].item.started_at) ?? -Infinity) > since)) start += 1;
  return quiet && start === first ? ranked.length : start;
}

// meiva:note
// Group the continuous display stream into maximal secondary TurnBlocks in one
// single pass across compact boundaries and transition buffers, while retaining
// each member's own (source, rank, index) for scroll anchors and DOM windowing.
// meiva:link ui/web/src/docs/frontend-components/timeline-view/continuous-segments.md
export function groupTimelineSegments(
  canonicalItems: readonly BackendTimelineItem[],
  compactBuffer: CompactTransitionBuffer | null = null,
  currentItems: readonly BackendTimelineItem[] = canonicalItems,
  showPendingWork = true,
  isMetadataOnly?: MarkdownMetadataClassifier,
  liveSinceMs: number | null = null,
): RankedTimelineGroup[] {
  const ranked: RankedTimelineItem[] = compactBuffer
    ? [
        ...compactBuffer.rows.map((row, index) => ({
          item: row.item,
          source: "buffer" as const,
          rank: row.rank,
          index,
        })),
        ...currentItems.map((item, offset) => ({
          item,
          source: "canonical" as const,
          rank: parseItemIdParts(item.item_id)?.rank ?? 0,
          index: compactBuffer.rows.length + offset,
        })),
      ]
    : canonicalItems.map((item, index) => ({
        item,
        source: "canonical" as const,
        rank: parseItemIdParts(item.item_id)?.rank ?? 0,
        index,
      }));

  const groups: RankedTimelineGroup[] = [];
  let run: RankedTimelineItem[] = [];
  let runStartIndex = 0;
  let prompt: RankedTimelineItem | null = null;
  let workIndex = 0;
  let afterReply = false;
  let pickupAt: number | null = null;

  const flush = (
    answer?: BackendTimelineItem, pending = false, closesAt: number | null = null,
  ): RankedTimelineItem | undefined => {
    const owner = prompt;
    prompt = null;
    const visibleRun = run.filter(({ item }) => !item.runtimeTurnBoundary);
    const hasDetails = visibleRun.some(({ item }) => !isWorkPlaceholder(item));
    const markersOnly = visibleRun.length === 0 && run.length > 0;
    const showPending = pending && (visibleRun.length > 0 || owner !== null);
    if (markersOnly || (!hasDetails && !showPending)) {
      run = [];
      return answer !== undefined ? (owner ?? undefined) : undefined;
    }
    const details = run.map((member) => member.item);
    const summary = workSegmentTiming(summarizeTurn(details), pickupAt, closesAt);
    const members = hasDetails
      ? visibleRun.filter(({ item }) => !isWorkPlaceholder(item) || isLiveExecution(item))
      : visibleRun;
    const group: RankedTimelineGroup = {
      kind: "turn", members, hasDetails, summary, prompt: owner,
    };
    groups.splice(owner ? workIndex : runStartIndex, 0, group);
    run = [];
    return undefined;
  };

  const held = showPendingWork ? heldPickupStart(ranked, liveSinceMs, isMetadataOnly) : ranked.length;
  for (const member of ranked.slice(0, held)) {
    const { item } = member;
    if (!item.runtimeTurnBoundary && isSilentTimelineItem(item, isMetadataOnly)) continue;
    if (item.runtimeTurnBoundary || classifyItem(item) === "secondary") {
      if (run.length === 0) runStartIndex = groups.length;
      run.push(member);
      continue;
    }

    if (item.kind === "agent_chat") {
      const slot = flush(item);
      groups.push(slot ? { kind: "single", member, slot } : { kind: "single", member });
      afterReply = true;
      pickupAt = null;
      continue;
    }
    const openingBoundary = item.kind === "inbound_chat" && run.at(-1)?.item.runtimeTurnBoundary === "turn_opened"
      ? run.pop()
      : undefined;
    const pickedUpAt = item.runtimePickup === "steer" ? parseServerTimestampMs(item.started_at) : null;
    if (run.length > 0) flush(undefined, false, pickedUpAt);
    pickupAt = pickedUpAt;
    groups.push({ kind: "single", member });
    if (openingBoundary !== undefined) {
      runStartIndex = groups.length;
      run.push(openingBoundary);
    }
    afterReply = false;
    if (item.kind === "inbound_chat" && item.source === "user" && Boolean(item.browser_send_id)) {
      prompt = member;
      workIndex = groups.length;
    } else if (prompt !== null) {
      workIndex = groups.length;
    }
  }
  flush(undefined, showPendingWork && !afterReply);
  for (const member of ranked.slice(held)) {
    if (!isSilentTimelineItem(member.item, isMetadataOnly)) groups.push({ kind: "single", member, held: true });
  }
  return groups;
}
