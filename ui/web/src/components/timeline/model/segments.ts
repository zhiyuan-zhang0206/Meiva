import type { CompactTransitionBuffer } from "@/lib/layout/compact-transition";
import { parseItemIdParts } from "@/lib/timeline/timeline";
import type { BackendTimelineItem } from "@/lib/contracts/types";

import {
  classifyItem,
  inboundKind,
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
    }
  | {
      readonly kind: "turn";
      readonly members: readonly RankedTimelineItem[];
      readonly hasDetails: boolean;
      readonly summary: TurnSummary;
      readonly prompt: RankedTimelineItem | null;
    };

export function isHumanMessageGroup(
  group: RankedTimelineGroup | undefined,
): group is Extract<RankedTimelineGroup, { kind: "single" }> {
  return group?.kind === "single" && group.member.item.kind === "inbound_chat" &&
    inboundKind(group.member.item.source) === "human";
}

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
    const activeOwner = answer === undefined && owner?.item.ownerWorkTurn?.active === true;
    const showPending = activeOwner || (pending && (visibleRun.length > 0 || owner !== null));
    if (markersOnly || (!hasDetails && !showPending)) {
      run = [];
      return answer !== undefined ? (owner ?? undefined) : undefined;
    }
    const details = run.map((member) => member.item);
    const measured = summarizeTurn(details);
    const ownerWork = details[0]?.ownerWorkTurn ?? owner?.item.ownerWorkTurn;
    const summary = ownerWork
      ? details.length === 0 ? {
        ...measured,
        startedAtMs: parseServerTimestampMs(ownerWork.startedAt),
        endedAtMs: parseServerTimestampMs(ownerWork.endedAt),
      } : measured
      : workSegmentTiming(measured, pickupAt, closesAt);
    const members = hasDetails
      ? visibleRun.filter(({ item }) => !isWorkPlaceholder(item) || isLiveExecution(item) ||
        (item.ownerWorkTurn?.active && item.activity_pending))
      : visibleRun;
    const group: RankedTimelineGroup = {
      kind: "turn", members, hasDetails, summary, prompt: owner,
    };
    groups.splice(owner ? workIndex : runStartIndex, 0, group);
    run = [];
    return undefined;
  };

  for (const member of ranked) {
    const { item } = member;
    if (!item.runtimeTurnBoundary && isSilentTimelineItem(item, isMetadataOnly)) continue;
    const activeOwnerInput = item.kind === "inbound_chat" && item.ownerWorkTurn?.active === true;
    if (item.runtimeTurnBoundary || (!activeOwnerInput && classifyItem(item) === "secondary")) {
      const previous = run.at(-1);
      if (previous && previous.item.ownerWorkTurn?.id !== item.ownerWorkTurn?.id) flush();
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
    if (pickedUpAt === null || !isHumanMessageGroup(groups.at(-1))) pickupAt = pickedUpAt;
    groups.push({ kind: "single", member });
    if (openingBoundary !== undefined) {
      runStartIndex = groups.length;
      run.push(openingBoundary);
    }
    afterReply = false;
    if (item.kind === "inbound_chat" && (
      (item.source === "user" && Boolean(item.browser_send_id)) || activeOwnerInput
    )) {
      prompt = member;
      workIndex = groups.length;
    } else if (prompt !== null) {
      workIndex = groups.length;
    }
  }
  flush(undefined, showPendingWork && !afterReply);
  return groups;
}
