import type { BackendTimelineItem } from "@/lib/contracts/types";
import { isDisplayOnlyItemId, isLiveOverlayId, isReattachedTimelineContext, standingHeadNoteIds } from "@/lib/timeline/timeline";

import { isFromUser, isSilentTimelineItem, type MarkdownMetadataClassifier } from "../model/runs";
import { displayPayloadFor, isUserFacingAssistantMessage } from "../model/visibility";
import type { RowRef } from "./dom";
import { identify, rankOf } from "./rows";
import type { TailDeparture } from "./saved";

// An answer that waits for a turn stands below the work, so replies yet to come land above it.
const isHumanMessage = (item: BackendTimelineItem) => isFromUser(item) && !item.waiting_input;
const isReply = (item: BackendTimelineItem, isMetadataOnly?: MarkdownMetadataClassifier) =>
  isUserFacingAssistantMessage(item) && !isLiveOverlayId(item.item_id) &&
  !isSilentTimelineItem(item, isMetadataOnly);
const refOf = (item: BackendTimelineItem): RowRef => ({
  itemId: item.item_id,
  rank: rankOf(item),
});

export function tailDeparture(
  items: readonly BackendTimelineItem[], isMetadataOnly?: MarkdownMetadataClassifier,
): TailDeparture {
  const last = items.findLast((item) => !isDisplayOnlyItemId(item.item_id) &&
    (isHumanMessage(item) ? !isSilentTimelineItem(item) : isReply(item, isMetadataOnly)));
  return last ? {
    last: identify(refOf(last), items),
    ...(last.partial ? { partialPayload: last.payload } : {}),
  } : { last: null };
}

interface MeivaHarnessLocator {
  version: 1;
  source: "meiva";
  agent_id: number;
  epoch: string;
  checkpoint_id?: string;
  message_id?: string;
  inbound_id?: number;
  block: number;
}

function meivaHarnessLocator(value: string): MeivaHarnessLocator | null {
  try {
    const bytes = Uint8Array.from(atob(value.replace(/-/g, "+").replace(/_/g, "/")), (byte) => byte.charCodeAt(0));
    const parsed: unknown = JSON.parse(new TextDecoder().decode(bytes));
    if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) return null;
    if (
      !("version" in parsed) || parsed.version !== 1 ||
      !("source" in parsed) || parsed.source !== "meiva" ||
      !("agent_id" in parsed) || typeof parsed.agent_id !== "number" ||
      !("epoch" in parsed) || typeof parsed.epoch !== "string" ||
      !("block" in parsed) || typeof parsed.block !== "number"
    ) {
      return null;
    }
    const checkpointId = "checkpoint_id" in parsed && typeof parsed.checkpoint_id === "string" ? parsed.checkpoint_id : undefined;
    const messageId = "message_id" in parsed && typeof parsed.message_id === "string" ? parsed.message_id : undefined;
    const inboundId = "inbound_id" in parsed && typeof parsed.inbound_id === "number" ? parsed.inbound_id : undefined;
    if (messageId === undefined && inboundId === undefined) return null;
    return {
      version: 1,
      source: "meiva",
      agent_id: parsed.agent_id,
      epoch: parsed.epoch,
      block: parsed.block,
      ...(checkpointId !== undefined ? { checkpoint_id: checkpointId } : {}),
      ...(messageId !== undefined ? { message_id: messageId } : {}),
      ...(inboundId !== undefined ? { inbound_id: inboundId } : {}),
    };
  } catch {
    return null;
  }
}

// meiva:link ui/web/src/docs/frontend-components/timeline-view/sticky-scroll.md
function archivedDepartureIndex(items: readonly BackendTimelineItem[], locator: string): number {
  const before = meivaHarnessLocator(locator);
  if (!before || before.checkpoint_id != null) return -1;
  return items.findIndex((item) => {
    const after = item.reading_locator ? meivaHarnessLocator(item.reading_locator) : null;
    return after?.checkpoint_id != null && after.agent_id === before.agent_id &&
      after.epoch === before.epoch && after.block === before.block &&
      after.message_id === before.message_id && after.inbound_id === before.inbound_id;
  });
}

function departureIndex(
  items: readonly BackendTimelineItem[], departure: TailDeparture,
): number {
  const { last, partialPayload } = departure;
  if (last === null) return -1;
  if (last.locator) {
    const exact = items.findIndex((item) => item.reading_locator === last.locator);
    return exact >= 0 ? exact : archivedDepartureIndex(items, last.locator);
  }
  return items.findIndex((item) => item.item_id === last.row.itemId && rankOf(item) === last.row.rank &&
    item.kind === last.content?.kind && (partialPayload !== undefined || item.payload === last.content.payload));
}

export function unreadBoundary(
  items: readonly BackendTimelineItem[], reveal: { itemId: string | null },
  departure: TailDeparture | undefined,
  isMetadataOnly?: MarkdownMetadataClassifier,
): { row: RowRef | null; needsOlder: boolean } {
  const { itemId } = reveal;
  const delivery = itemId === null ? -1 : items.findIndex((item) => item.item_id === itemId && !isSilentTimelineItem(item, isMetadataOnly));
  const watermark = departure ? departureIndex(items, departure) : -1;
  const missingDeparture = departure?.last != null && watermark === -1;
  let index = delivery;
  if (departure && !(missingDeparture && delivery >= 0)) {
    const partialPrefix = departure.partialPayload?.trimEnd();
    index = items.findIndex((item, position) => {
      const candidateText = displayPayloadFor(item);
      const grewAtWatermark = position === watermark && partialPrefix !== undefined && partialPrefix.length > 0 &&
        candidateText.startsWith(partialPrefix) && candidateText.trimEnd().length > partialPrefix.length;
      if (position <= watermark && !grewAtWatermark) return false;
      if (position === delivery) return true;
      return isReply(item, isMetadataOnly);
    });
  }
  if (index < 0) return { row: null, needsOlder: missingDeparture };
  const reply = items[index];
  const row = refOf(reply);
  if (reply.kind !== "assistant_message" || reply.non_human_wake) return { row, needsOlder: missingDeparture };
  const headNotes = standingHeadNoteIds(items);
  for (let before = index - 1; before >= 0; before--) {
    const item = items[before];
    if (isSilentTimelineItem(item, isMetadataOnly)) continue;
    if (rankOf(item) === row.rank) {
      if (isHumanMessage(item)) return { row: refOf(item), needsOlder: missingDeparture };
      if (item.kind === "system_note" && item.note_type === "compact_summary" && row.rank > 0) return { row, needsOlder: missingDeparture };
      if (isReattachedTimelineContext(item) || headNotes.has(item.item_id)) continue;
      if (item.kind === "reasoning" || item.kind === "tool_call" || item.kind === "tool_call_output" ||
          (item.kind === "system_note" && (item.note_type === "attach" || item.source === "reply_visibility"))) continue;
    }
    return { row, needsOlder: missingDeparture };
  }
  return { row, needsOlder: true };
}
