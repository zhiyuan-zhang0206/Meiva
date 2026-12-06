import type { BackendTimelineItem } from "../contracts/types";

export const instant = (text: string | null | undefined) => Date.parse(text ?? "");

export function sameObservedReply(before: string, after: string): boolean {
  const normalized = (text: string) => text.replace(/\r\n?/g, "\n").normalize("NFC").trim();
  return before === after || normalized(before) === normalized(after);
}

export function canAnchorReply(item: BackendTimelineItem): boolean {
  return item.kind === "agent_reasoning" || item.kind === "agent_code";
}

export function isTimedWork(item: BackendTimelineItem): boolean {
  return canAnchorReply(item) || item.kind === "code_output" ||
    (item.kind === "agent_chat" && item.user_facing === false);
}

const isVisibleReply = (item: BackendTimelineItem) => item.kind === "agent_chat" && item.user_facing !== false;

// meiva:link ui/web/src/docs/frontend-components/timeline-view/deep-collapse.md
export function restorePrePickupOrder(
  kept: BackendTimelineItem[],
  moved: ReadonlyMap<string, readonly BackendTimelineItem[]>,
  nextWorkBlocks: ReadonlyMap<string, string>,
  workIdentity: (itemId: string) => string | null,
): BackendTimelineItem[] {
  if (moved.size === 0) return kept;
  const ordered = kept.flatMap((item) => [
    ...(moved.get(item.item_id)?.filter((late) => !isVisibleReply(late)).sort(
      (a, b) => instant(a.started_at) - instant(b.started_at),
    ) ?? []),
    item,
  ]);
  if (!Array.from(moved.values()).some((rows) => rows.some(isVisibleReply))) return ordered;
  const insertions = new Map<string, BackendTimelineItem[]>();
  const precedingWork = new Map<string, string>();
  for (const item of ordered) {
    for (const reply of moved.get(item.item_id) ?? []) {
      if (!isVisibleReply(reply)) continue;
      const targetBlock = nextWorkBlocks.get(reply.item_id);
      const target = (targetBlock ? precedingWork.get(targetBlock) : undefined) ?? item.item_id;
      appendBeforePickup(insertions, target, reply);
    }
    if (!canAnchorReply(item)) continue;
    const identity = workIdentity(item.item_id);
    if (identity !== null && !precedingWork.has(identity)) precedingWork.set(identity, item.item_id);
  }
  return ordered.flatMap((item) => [...(insertions.get(item.item_id) ?? []), item]);
}

export function appendBeforePickup(
  byPickup: Map<string, BackendTimelineItem[]>, pickup: string, item: BackendTimelineItem,
): void {
  const collected = byPickup.get(pickup) ?? [];
  collected.push(item);
  byPickup.set(pickup, collected);
}
