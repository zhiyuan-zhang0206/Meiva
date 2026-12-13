import type {
  FrozenChatTimelineEntry,
  FrozenChatTimelineOptions,
  FrozenChatTimelinePage,
  RuntimeTimelinePage,
} from "@/lib/contracts/types";

export type { FrozenChatTimelineOptions, FrozenChatTimelinePage } from "@/lib/contracts/types";

type Event = RuntimeTimelinePage["items"][number];
const ZERO = BigInt(0);
const MAX_SEQ = BigInt("9223372036854775807");

function sequence(value: string): bigint {
  if (!/^(0|[1-9][0-9]{0,18})$/.test(value) || BigInt(value) > MAX_SEQ) {
    throw new Error("Invalid frozen Chat cursor");
  }
  return BigInt(value);
}

function compareEntries(left: FrozenChatTimelineEntry, right: FrozenChatTimelineEntry): number {
  const a = sequence(left.id);
  const b = sequence(right.id);
  return a < b ? -1 : a > b ? 1 : 0;
}

function event(entry: FrozenChatTimelineEntry, agentId: number, contextId: string): Event {
  if (
    sequence(entry.id) === ZERO || sequence(entry.legacy_id) === ZERO ||
    (entry.content === null) !== entry.reply_unavailable ||
    (entry.kind === "input") !== (entry.seen === null) ||
    !Number.isFinite(Date.parse(entry.created_at))
  ) {
    throw new Error("Invalid frozen Chat entry");
  }
  const input = entry.kind === "input";
  const legacyNumber = Number(entry.legacy_id);
  const inboundId = input && Number.isSafeInteger(legacyNumber) ? legacyNumber : null;
  const body: Event["body"] = entry.content === null ? null : input
    ? { type: "input", text: entry.content, created_at: entry.created_at, source: "user", inbound_id: inboundId }
    : { type: "reply", text: entry.content, created_at: entry.created_at, user_facing: true };
  return {
    schema_version: 2,
    agent_id: agentId,
    seq: entry.id,
    epoch: 0,
    context_id: contextId,
    kind: entry.kind,
    source_key: `frozen-chat:${entry.kind}:${entry.legacy_id}:${entry.id}`,
    turn_id: null,
    block_id: null,
    provenance: input ? "inbound" : "unattributed",
    started_at: null,
    ended_at: null,
    body_state: body === null ? "no_body" : "available",
    body,
    frozenChat: {
      legacyId: entry.legacy_id,
      createdAt: entry.created_at,
      seen: entry.seen,
      attachmentUnavailable: entry.attachment_unavailable,
    },
  };
}

export function adaptFrozenTimelinePage(
  page: FrozenChatTimelinePage, options: FrozenChatTimelineOptions,
): RuntimeTimelinePage {
  const { agentId, snapshotAt, manifestSha256, direction, headSeq, afterSeq, throughSeq } = options;
  if (!Number.isSafeInteger(agentId) || agentId <= 0 || !Number.isFinite(Date.parse(snapshotAt))) {
    throw new Error("Invalid frozen Chat identity or snapshot time");
  }
  const ordered = [...page.entries].sort(compareEntries);
  if (new Set(ordered.map(({ id }) => id)).size !== ordered.length) {
    throw new Error("Frozen Chat page repeats a signed position");
  }
  const first = ordered[0]?.id;
  const last = ordered.at(-1)?.id;
  const forward = direction === "forward";
  if (page.next_after_id !== null && page.next_after_id !== (forward ? last : first)) {
    throw new Error("Frozen Chat cursor does not match its signed page");
  }
  const high = sequence(last ?? "0");
  const known = sequence(headSeq ?? "0");
  const head = high > known ? high : known;
  const after = sequence(afterSeq ?? "0");
  const through = throughSeq === undefined ? head : sequence(throughSeq);
  const scanned = !forward ? head
    : last === undefined ? (after < head ? after : head)
      : high < through ? high : through;
  const contextId = `frozen-chat:${agentId}:${manifestSha256 ?? snapshotAt}`;
  const visible = forward
    ? ordered.filter(({ id }) => sequence(id) > after && sequence(id) <= through)
    : ordered;
  return {
    head_seq: head.toString(),
    retention_floor: "0",
    scanned_through: scanned.toString(),
    active_epoch: null,
    active_context_id: contextId,
    active_turn_id: null,
    active_turn_started_at: null,
    older_before_seq: forward ? null : page.next_after_id,
    fence: [],
    fence_after_seq: null,
    reset_window: false,
    quote_eligible: [],
    items: visible.map((entry) => event(entry, agentId, contextId)),
    delivery_mode: "prefix",
    server_now: snapshotAt,
    frozenChat: true,
    ...(manifestSha256 === undefined ? {} : { frozenChatManifestSha256: manifestSha256 }),
  };
}
