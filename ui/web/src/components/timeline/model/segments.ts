import type { CompactTransitionBuffer } from "@/lib/layout/compact-transition";
import { parseItemIdParts } from "@/lib/timeline/timeline";
import type { BackendTimelineItem } from "@/lib/contracts/types";

import {
  classifyItem,
  isSilentTimelineItem,
  measuredWorkDuration,
  summarizeTurn,
  type TurnSummary,
} from "./runs";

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

  const flush = (answer?: BackendTimelineItem, pending = false): RankedTimelineItem | undefined => {
    const owner = prompt;
    prompt = null;
    const hasDetails = run.some(({ item }) => !isWorkPlaceholder(item));
    if (!hasDetails && (!pending || (run.length === 0 && owner === null))) {
      run = [];
      return answer !== undefined ? (owner ?? undefined) : undefined;
    }
    const details = run.map((member) => member.item);
    let summary = summarizeTurn(details);
    const duration = owner && answer ? measuredWorkDuration([...details, answer]) : null;
    if (duration !== null) summary = { ...summary, settledActiveMs: duration };
    const members = hasDetails
      ? run.filter(({ item }) => !isWorkPlaceholder(item) ||
        (item.kind === "code_output" && item.execStartedAt != null))
      : run;
    const group: RankedTimelineGroup = {
      kind: "turn", members, hasDetails, summary, prompt: owner,
    };
    groups.splice(owner ? workIndex : runStartIndex, 0, group);
    run = [];
    return undefined;
  };

  for (const member of ranked) {
    const { item } = member;
    if (isSilentTimelineItem(item)) continue;
    if (classifyItem(item) === "secondary") {
      if (run.length === 0) runStartIndex = groups.length;
      run.push(member);
      continue;
    }

    if (item.kind === "agent_chat") {
      const slot = flush(item);
      groups.push(slot ? { kind: "single", member, slot } : { kind: "single", member });
      afterReply = true;
      continue;
    }
    if (item.localSend && run.length > 0) {
      groups.push({ kind: "single", member });
      continue;
    }
    if (run.length > 0) flush();
    groups.push({ kind: "single", member });
    afterReply = false;
    const isLiveHumanPrompt =
      item.kind === "inbound_chat" &&
      item.source === "user" &&
      Boolean(item.browser_send_id) &&
      (!item.localSend || item.localSend.state === "sending" || item.localSend.state === "accepted");
    if (item.startsLocalWork && isLiveHumanPrompt) {
      prompt = member;
      workIndex = groups.length;
    } else if (prompt !== null) {
      workIndex = groups.length;
    } else if (isLiveHumanPrompt) {
      prompt = member;
      workIndex = groups.length;
    }
  }
  flush(undefined, showPendingWork && !afterReply);
  return groups;
}
