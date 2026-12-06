import type { BackendTimelineItem } from "../contracts/types";

export const instant = (text: string | null | undefined) => Date.parse(text ?? "");

export function isTimedWork(item: BackendTimelineItem): boolean {
  return item.kind === "agent_reasoning" || item.kind === "agent_code" ||
    item.kind === "code_output" || (item.kind === "agent_chat" && item.user_facing === false);
}

// meiva:link ui/web/src/docs/frontend-components/timeline-view/deep-collapse.md
export function restorePrePickupOrder(
  kept: BackendTimelineItem[],
  moved: ReadonlyMap<string, readonly BackendTimelineItem[]>,
  turnFor: (itemId: string) => string | null,
): BackendTimelineItem[] {
  const insertions = new Map<BackendTimelineItem, BackendTimelineItem[]>();
  let sectionStart = 0;
  for (const [index, item] of kept.entries()) {
    for (const late of moved.get(item.item_id) ?? []) {
      const turn = turnFor(late.item_id);
      const end = instant(late.ended_at);
      const target = turn !== null && late.kind === "agent_chat" && late.user_facing !== false
        ? kept.slice(sectionStart, index).find((candidate) =>
          isTimedWork(candidate) && turnFor(candidate.item_id) === turn && end <= instant(candidate.started_at),
        ) ?? item
        : item;
      const additions = insertions.get(target) ?? [];
      additions.push(late);
      insertions.set(target, additions);
    }
    if (item.kind === "inbound_chat" || (item.kind === "agent_chat" && item.user_facing !== false)) sectionStart = index + 1;
  }
  return kept.flatMap((item) => [
    ...(insertions.get(item)?.sort((a, b) => instant(a.started_at) - instant(b.started_at)) ?? []), item,
  ]);
}

export function appendBeforePickup(
  byPickup: Map<string, BackendTimelineItem[]>, pickup: string, item: BackendTimelineItem,
): void {
  const collected = byPickup.get(pickup) ?? [];
  collected.push(item);
  byPickup.set(pickup, collected);
}
