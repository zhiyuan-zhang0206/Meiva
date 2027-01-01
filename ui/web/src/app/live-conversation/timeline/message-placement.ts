import { parseServerTimestampMs } from "@/components/timeline/model/reasoning-clock";
import type { BackendTimelineItem, PendingChatMessage } from "@/lib/contracts/types";
import type { LocalSend } from "@/lib/state/local-sends";

export interface PlacedMessages {
  /** The message list. */
  readonly items: BackendTimelineItem[];
  /** The user's messages that wait behind a turn in progress. */
  readonly waiting: PendingChatMessage[];
  /** Whether the host has, or is being sent, a message that no turn has read. */
  readonly unread: boolean;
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
    // The work counts from here until the host names the time it got the message.
    started_at: send.postedAt === undefined ? undefined : new Date(send.postedAt).toISOString(),
    show_timestamp: true,
    inbound_id: null,
    browser_send_id: send.id,
    quote: send.quote,
    files: send.files.length > 0 ? [...send.files] : null,
    images: null,
    image_dimensions: null,
    markdown_image_dimensions: null,
    image_captions: null,
    runtimeQuoteMode: "unavailable",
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
// the host holds: it waits behind work already running until its input belongs to that turn.
// The active turn's inputs join the list in inbox order before the record settles. An unread
// message shown in the list stands between the turns that began before and after it was sent.
// meiva:link ui/web/src/docs/frontend-data-flow/optimistic-send.md
export function placeMessages(
  rows: readonly BackendTimelineItem[],
  sends: readonly LocalSend[],
  turnStartedAt: number | null,
  activeTurnInboxIds: readonly number[] = [],
): PlacedMessages {
  const list: BackendTimelineItem[] = [];
  const unread: BackendTimelineItem[] = [];
  const waitingNotes: BackendTimelineItem[] = [];
  const known = new Set<string>();
  const pickedUpIds = new Set(activeTurnInboxIds);
  for (const row of rows) {
    if (row.browser_send_id) known.add(row.browser_send_id);
    if (row.status !== "pending") {
      list.push(row);
      continue;
    }
    const midturn = turnStartedAt !== null && turnStartedAt < sentAtMs(row);
    if (row.inbound_id != null && !midturn && pickedUpIds.has(row.inbound_id)) {
      list.push(asSent(row));
    } else if (row.kind === "user_message") {
      unread.push(row);
    } else if (row.inbound_id != null && midturn) {
      waitingNotes.push({ ...row, waiting_input: true });
    } else {
      list.push(row);
    }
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
  return { items: [...list, ...waitingNotes], waiting, unread: unread.some((message) => !held.has(message)) };
}
