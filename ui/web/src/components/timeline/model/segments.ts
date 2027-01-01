import { parseItemIdParts } from "@/lib/timeline/timeline";
import type { BackendTimelineItem } from "@/lib/contracts/types";

import {
  classifyItem,
  isSilentTimelineItem,
  summarizeTurn,
  type MarkdownMetadataClassifier,
  type TurnSummary,
} from "./runs";
import { isLiveExecution } from "./reasoning-clock";
import { workSpan, type WorkSpan } from "./work-span";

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
      readonly summary: TurnSummary;
      readonly span: WorkSpan;
      // The first of the inputs directly above the work, which names its row before it has steps.
      readonly prompt: RankedTimelineItem | null;
    };

/** The React identity of a row: a sent message keeps it from the click through every stage. */
export function renderKeyOf(item: BackendTimelineItem): string {
  return item.kind === "user_message" && item.browser_send_id ? item.browser_send_id : item.item_id;
}

function isWorkPlaceholder(item: BackendTimelineItem): boolean {
  if (item.payload.trim() !== "" || item.images?.length || item.files?.length) return false;
  switch (item.kind) {
    case "reasoning":
      return true;
    case "tool_call":
      return !item.source;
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
  working = true,
  isMetadataOnly?: MarkdownMetadataClassifier,
): RankedTimelineGroup[] {
  const ranked: RankedTimelineItem[] = items.map((item, index) => ({
    item,
    rank: parseItemIdParts(item.item_id)?.rank ?? 0,
    index,
  }));

  const groups: RankedTimelineGroup[] = [];
  const waiting: RankedTimelineGroup[] = [];
  let run: RankedTimelineItem[] = [];
  let runStartIndex = 0;
  let prompt: RankedTimelineItem | null = null;
  let above: BackendTimelineItem[] = [];
  let workIndex = 0;
  let reply: BackendTimelineItem | null = null;

  const flush = (answer?: BackendTimelineItem, pending = false): RankedTimelineItem | undefined => {
    const promptMember = prompt;
    const messages = above;
    prompt = null;
    above = [];
    const hasDetails = run.some(({ item }) => !isWorkPlaceholder(item));
    const details = run.map((member) => member.item);
    const hasLiveItem = run.some(({ item }) => item.status === "streaming" || item.status === "pending");
    const showPending = answer === undefined && (hasLiveItem || pending);
    if (!hasDetails && !showPending) {
      run = [];
      return answer !== undefined ? (promptMember ?? undefined) : undefined;
    }
    const summary = summarizeTurn(details);
    const members = hasDetails
      ? run.filter(({ item }) => !isWorkPlaceholder(item) || isLiveExecution(item))
      : run;
    const group: RankedTimelineGroup = {
      kind: "turn", members, hasDetails, summary, prompt: promptMember,
      span: workSpan({ above: messages, work: details, before: reply, answer: answer ?? null }),
    };
    groups.splice(promptMember ? workIndex : runStartIndex, 0, group);
    run = [];
    return undefined;
  };

  for (const member of ranked) {
    const { item } = member;
    if (isSilentTimelineItem(item, isMetadataOnly)) continue;
    if (item.waiting_input) {
      waiting.push({ kind: "single", member });
      continue;
    }
    if (classifyItem(item) === "secondary") {
      if (run.length === 0) runStartIndex = groups.length;
      run.push(member);
      continue;
    }

    if (item.kind === "assistant_message") {
      const slot = flush(item);
      groups.push(slot ? { kind: "single", member, slot } : { kind: "single", member });
      reply = item;
      continue;
    }
    if (run.length > 0) flush();
    groups.push({ kind: "single", member });
    reply = null;
    prompt ??= member;
    above.push(item);
    workIndex = groups.length;
  }
  flush(undefined, working && reply === null);
  return groups.concat(waiting);
}
