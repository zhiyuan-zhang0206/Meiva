import type { BackendTimelineItem } from "../contracts/types";

export const instant = (text: string | null | undefined) => Date.parse(text ?? "");

export function isTimedWork(item: BackendTimelineItem): boolean {
  return item.kind === "agent_reasoning" || item.kind === "agent_code" || item.kind === "code_output" ||
    (item.kind === "agent_chat" && item.user_facing === false);
}

// meiva:link ui/web/src/docs/frontend-components/timeline-view/deep-collapse.md
export function restorePrePickupOrder(
  kept: readonly BackendTimelineItem[],
  moved: ReadonlyMap<string, readonly BackendTimelineItem[]>,
): BackendTimelineItem[] {
  return kept.flatMap((item) => [...(moved.get(item.item_id) ?? []), item]);
}

export function appendTo<V>(lists: Map<string, V[]>, key: string, value: V): void {
  const collected = lists.get(key) ?? [];
  collected.push(value);
  lists.set(key, collected);
}
