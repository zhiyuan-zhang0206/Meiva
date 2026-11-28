import type { CompactTransitionBuffer } from "@/lib/layout/compact-transition";
import { parseItemIdParts } from "@/lib/timeline/timeline";
import type { BackendTimelineItem } from "@/lib/contracts/types";
import { parseEpochItemId } from "@/lib/fold";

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
    }
  | {
      readonly kind: "turn";
      readonly members: readonly RankedTimelineItem[];
      readonly summary: TurnSummary;
      readonly prompt: RankedTimelineItem | null;
      readonly answered: boolean;
    };

function nativeMessagePosition(id: string) {
  const epoch = parseEpochItemId(id);
  const local = epoch?.local ?? id;
  if (local.split(".").at(-2)?.startsWith("h")) return null;
  const parts = parseItemIdParts(local);
  return parts ? { ...parts, epoch: epoch?.epoch } : null;
}

function followsNativeMessage(previous: RankedTimelineItem, next: RankedTimelineItem): boolean {
  if (previous.source !== next.source || previous.rank !== next.rank) return false;
  const before = nativeMessagePosition(previous.item.item_id);
  const after = nativeMessagePosition(next.item.item_id);
  return before !== null && after !== null && before.epoch === after.epoch &&
    before.rank === after.rank && before.checkpointId === after.checkpointId &&
    before.msg + 1 === after.msg && after.block === 0;
}

function legacyDirectPrompt(rows: readonly RankedTimelineItem[], index: number, hasMoreOlder: boolean) {
  if (index < 1) return null;
  const reply = rows[index];
  const prompt = rows[index - 1];
  if (prompt.item.kind !== "inbound_chat" || prompt.item.source !== "user" ||
      (prompt.item.source_inbound_id ?? prompt.item.inbound_id) == null ||
      reply.item.partial || reply.item.interrupted || !followsNativeMessage(prompt, reply)) return null;

  const preceding = index > 1 ? rows[index - 2] : undefined;
  const hasPrecedingMessage = preceding !== undefined && followsNativeMessage(preceding, prompt);
  if (hasMoreOlder && !hasPrecedingMessage) return null;
  if (hasPrecedingMessage && preceding.item.kind === "inbound_chat") return null;
  return prompt;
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
  hasMoreOlder = false,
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
  let prompt: RankedTimelineItem | null = null;
  let workIndex = 0;

  const flush = (answer?: BackendTimelineItem) => {
    const answered = prompt !== null && answer !== undefined;
    if (run.length === 0 && !prompt?.item.startsLocalWork && !answered) return;
    const details = run.map((member) => member.item);
    let summary = summarizeTurn(details);
    const duration = answered ? measuredWorkDuration([...details, answer]) : null;
    if (duration !== null) summary = { ...summary, settledActiveMs: duration };
    const group: RankedTimelineGroup = { kind: "turn", members: run, summary, prompt, answered };
    if (prompt) groups.splice(workIndex, 0, group);
    else groups.push(group);
    run = [];
    prompt = null;
  };

  for (const [index, member] of ranked.entries()) {
    const { item } = member;
    if (isSilentTimelineItem(item)) continue;
    if (classifyItem(item) === "secondary") {
      run.push(member);
      continue;
    }

    if (item.kind === "agent_chat") {
      if (prompt === null && run.length === 0) {
        prompt = legacyDirectPrompt(ranked, index, hasMoreOlder);
        workIndex = groups.length;
      }
      flush(item);
    } else if (run.length > 0) {
      flush();
    }
    groups.push({ kind: "single", member });
    if (item.kind === "inbound_chat" && item.source === "user" &&
        item.browser_send_id && (!item.localSend || item.startsLocalWork) && prompt === null) {
      prompt = member;
      workIndex = groups.length;
    }
  }
  flush();
  return groups;
}
