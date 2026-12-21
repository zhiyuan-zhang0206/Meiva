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
      readonly hostActive: boolean | null;
      readonly summary: TurnSummary;
      readonly prompt: RankedTimelineItem | null;
    };

export function isPendingUserMessage(item: BackendTimelineItem): boolean {
  return item.kind === "user_message" && item.status === "pending";
}

export function isHumanMessageGroup(
  group: RankedTimelineGroup | undefined,
): group is Extract<RankedTimelineGroup, { kind: "single" }> {
  return group?.kind === "single" && group.member.item.kind === "user_message" &&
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
    case "reasoning":
      return true;
    case "tool_call":
      return !item.source;
    case "tool_call_output":
      return item.execPending === true;
    default:
      return false;
  }
}

// meiva:note
// Group the continuous display stream into maximal secondary TurnBlocks in one
// single pass across compact boundaries, while retaining each member's own
// (rank, index) for scroll anchors and DOM windowing.
// meiva:link ui/web/src/docs/frontend-components/timeline-view/continuous-segments.md
export function groupTimelineSegments(
  items: readonly BackendTimelineItem[],
  showPendingWork = true,
  isMetadataOnly?: MarkdownMetadataClassifier,
): RankedTimelineGroup[] {
  const ranked: RankedTimelineItem[] = items.map((item, index) => ({
    item,
    rank: parseItemIdParts(item.item_id)?.rank ?? 0,
    index,
  }));

  const groups: RankedTimelineGroup[] = [];
  const deferredPending: RankedTimelineItem[] = [];
  let run: RankedTimelineItem[] = [];
  let runStartIndex = 0;
  let prompt: RankedTimelineItem | null = null;
  let workIndex = 0;
  let afterReply = false;
  let pickupAt: number | null = null;

  const flush = (
    answer?: BackendTimelineItem, pending = false, closesAt: number | null = null,
  ): RankedTimelineItem | undefined => {
    const promptMember = prompt;
    prompt = null;
    const visibleRun = run.filter(({ item }) => !item.runtimeTurnBoundary);
    const hasDetails = visibleRun.some(({ item }) => !isWorkPlaceholder(item));
    const markersOnly = visibleRun.length === 0 && run.length > 0;
    const details = run.map((member) => member.item);
    const hostTurns = [promptMember?.item, ...details].flatMap((item) => item?.hostWorkTurn ?? []);
    const closedByAnswer = answer !== undefined && !answer.partial;
    const rawHostActive = hostTurns.length ? hostTurns.some((turn) => turn.active) : null;
    const hostActive = rawHostActive === null ? null : (!closedByAnswer && rawHostActive);
    const activeHost = answer === undefined && hostActive === true;
    const hasLiveItem = visibleRun.some(({ item }) => item.status === "streaming" || item.status === "pending");
    const showPending = activeHost || (answer === undefined && (hasLiveItem || (pending && (visibleRun.length > 0 || promptMember !== null))));
    if (markersOnly || (!hasDetails && !showPending)) {
      run = [];
      return answer !== undefined ? (promptMember ?? undefined) : undefined;
    }
    const measured = summarizeTurn(details, promptMember?.item, closedByAnswer);
    const summary = hostActive === null ? workSegmentTiming(measured, pickupAt, closesAt) : measured;
    const members = hasDetails
      ? visibleRun.filter(({ item }) => !isWorkPlaceholder(item) || isLiveExecution(item) ||
        (item.hostWorkTurn?.active && item.activity_pending))
      : visibleRun;
    const group: RankedTimelineGroup = {
      kind: "turn", members, hasDetails, hostActive, summary, prompt: promptMember,
    };
    groups.splice(promptMember ? workIndex : runStartIndex, 0, group);
    run = [];
    return undefined;
  };

  for (const member of ranked) {
    const { item } = member;
    if (!item.runtimeTurnBoundary && isSilentTimelineItem(item, isMetadataOnly)) continue;
    // Pending inbox user messages have not yet entered the LLM messages list; render them in the
    // trailing pending section (preserving their seq order) so running turns are never split.
    if (isPendingUserMessage(item)) {
      deferredPending.push(member);
      continue;
    }
    const activeHostInput = item.kind === "user_message" && inboundKind(item.source) === "human" &&
      item.hostWorkTurn?.active === true;
    if (item.runtimeTurnBoundary || classifyItem(item) === "secondary") {
      if (run.length === 0) runStartIndex = groups.length;
      run.push(member);
      continue;
    }

    if (item.kind === "assistant_message") {
      const slot = flush(item);
      groups.push(slot ? { kind: "single", member, slot } : { kind: "single", member });
      afterReply = true;
      pickupAt = null;
      continue;
    }
    const openingBoundary = item.kind === "user_message" && run.at(-1)?.item.runtimeTurnBoundary === "turn_opened"
      ? run.pop()
      : undefined;
    const pickedUpAt = item.runtimePickup === "steer" ? parseServerTimestampMs(item.started_at) : null;
    if (run.length > 0 || (item.kind === "user_message" && prompt !== null)) {
      flush(undefined, false, pickedUpAt);
    }
    if (pickedUpAt === null || !isHumanMessageGroup(groups.at(-1))) pickupAt = pickedUpAt;
    groups.push({ kind: "single", member });
    if (openingBoundary !== undefined) {
      runStartIndex = groups.length;
      run.push(openingBoundary);
    }
    afterReply = false;
    if (item.kind === "user_message" && (
      (item.source === "user" && Boolean(item.browser_send_id)) || activeHostInput
    )) {
      prompt = member;
      workIndex = groups.length;
    } else if (prompt !== null) {
      workIndex = groups.length;
    }
  }
  flush(undefined, showPendingWork && !afterReply);
  for (const member of deferredPending) {
    groups.push({ kind: "single", member });
  }
  return groups;
}
