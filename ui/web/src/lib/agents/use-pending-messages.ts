// meiva:note
// Drop pending inbounds already visible in the timeline (task #3683). An external-harness chat
// leaves the host's pending list only once the provider confirms it, so the strip could show a
// message the timeline already carries when the reads land at different moments. The conversation
// wins.
export function withoutTimelineDuplicates<Item extends { readonly id: number }>(
  pending: readonly Item[],
  timelineItems: readonly { readonly inbound_id: number | null }[],
): Item[] {
  const inTimeline = new Set<number>();
  for (const item of timelineItems) {
    if (item.inbound_id !== null) inTimeline.add(item.inbound_id);
  }
  return pending.filter((p) => !inTimeline.has(p.id));
}
