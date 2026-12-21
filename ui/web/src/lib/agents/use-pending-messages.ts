// meiva:note
// Drop pending inbounds already visible in the timeline. Only non-pending items count
// as present in the message list; a status === "pending" row still belongs exclusively to Pending
// until the backend confirms LLM context entry.
export function withoutTimelineDuplicates<Item extends { readonly id: number }>(
  pending: readonly Item[],
  timelineItems: readonly { readonly inbound_id: number | null; readonly status?: string }[],
): Item[] {
  const inTimeline = new Set<number>();
  for (const item of timelineItems) {
    if (item.inbound_id !== null && item.status !== "pending") inTimeline.add(item.inbound_id);
  }
  return pending.filter((p) => !inTimeline.has(p.id));
}
