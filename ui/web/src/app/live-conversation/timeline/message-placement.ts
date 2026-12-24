import { parseServerTimestampMs } from "@/components/timeline/model/reasoning-clock";
import type { BackendTimelineItem, PendingChatMessage } from "@/lib/contracts/types";
import type { LocalSend } from "@/lib/state/local-sends";

export interface PlacedMessages {
  /** The message list. */
  readonly items: BackendTimelineItem[];
  /** The user's messages that wait behind a turn in progress. */
  readonly waiting: PendingChatMessage[];
  /** When the oldest message that no turn has read reached the host or left for it; null without one. */
  readonly unreadSince: string | null;
}

function localItem(send: LocalSend): BackendTimelineItem {
  const sentAt = new Date(send.sentAt).toISOString();
  return {
    item_id: `local:${send.id}`,
    kind: "user_message",
    status: "pending",
    source: "user",
    payload: send.content,
    created_at: sentAt,
    // The working block counts from here until the host names its own time.
    started_at: send.postedAt === undefined ? undefined : new Date(send.postedAt).toISOString(),
    show_timestamp: true,
    inbound_id: null,
    browser_send_id: send.id,
    quote: send.quote,
    files: send.files.length > 0 ? [...send.files] : null,
    images: null,
    image_dimensions: null,
    image_captions: null,
    runtimeQuoteEligible: false,
  };
}

const sentAtMs = (item: BackendTimelineItem): number =>
  parseServerTimestampMs(item.created_at) ?? Number.POSITIVE_INFINITY;

const startedMs = (item: BackendTimelineItem): number | null =>
  parseServerTimestampMs(item.started_at) ?? parseServerTimestampMs(item.created_at);

/** When each turn among `items` began: the first time on any of its rows. */
function turnStarts(items: readonly BackendTimelineItem[]): Map<string, number> {
  const starts = new Map<string, number>();
  for (const item of items) {
    const at = startedMs(item);
    if (!item.turn_id || at === null) continue;
    starts.set(item.turn_id, Math.min(at, starts.get(item.turn_id) ?? at));
  }
  return starts;
}

/** An unread message drawn in the list looks like the row it becomes once a turn reads it. */
const asSent = (item: BackendTimelineItem): BackendTimelineItem =>
  ({ ...item, status: "completed", activity_pending: null });

function waitingMessage(item: BackendTimelineItem, index: number): PendingChatMessage {
  return {
    // A send the host has not named yet has no number; negative ones cannot collide with a row's.
    id: item.inbound_id ?? (item.seq === undefined ? -1 - index : Number(item.seq)),
    source: item.source ?? "user",
    sender: "user",
    content: item.payload,
    browser_send_id: item.browser_send_id ?? null,
    images: item.images ?? null,
    quote: item.quote ?? null,
    files: item.files,
  };
}

// meiva:note
// Where the user's unread messages stand. One rule for a message this page just sent and for one
// the host holds: it waits while a turn that began before it is still running; otherwise no work
// is ahead of it (the Agent is idle, or the running turn is its own) and it is in the list. In the
// list it stands after the work of every turn that began before it and ahead of what began after,
// which is where the host puts it when a turn reads it.
// meiva:link ui/web/src/docs/frontend-data-flow/optimistic-send.md
export function placeMessages(
  rows: readonly BackendTimelineItem[],
  sends: readonly LocalSend[],
  turnStartedAt: number | null,
): PlacedMessages {
  const list: BackendTimelineItem[] = [];
  const unread: BackendTimelineItem[] = [];
  const known = new Set<string>();
  for (const row of rows) {
    if (row.browser_send_id) known.add(row.browser_send_id);
    (row.kind === "user_message" && row.status === "pending" ? unread : list).push(row);
  }
  const held = new Set<BackendTimelineItem>();
  for (const send of sends) {
    if (known.has(send.id)) continue;
    const item = localItem(send);
    unread.push(item);
    // Still waiting for its uploads or an earlier message: nothing is working on it yet.
    if (send.postedAt === undefined) held.add(item);
  }

  const starts = turnStarts(list);
  const waiting: PendingChatMessage[] = [];
  for (const [index, message] of unread.entries()) {
    const sent = sentAtMs(message);
    if (turnStartedAt !== null && turnStartedAt < sent) {
      waiting.push(waitingMessage(message, index));
      continue;
    }
    let at = list.length;
    while (at > 0) {
      const before = list[at - 1];
      const began = (before.turn_id ? starts.get(before.turn_id) : undefined) ?? startedMs(before);
      if (began === null || began <= sent) break;
      at -= 1;
    }
    list.splice(at, 0, asSent(message));
  }
  const oldest = unread.find((message) => !held.has(message));
  return { items: list, waiting, unreadSince: oldest?.started_at ?? oldest?.created_at ?? null };
}
