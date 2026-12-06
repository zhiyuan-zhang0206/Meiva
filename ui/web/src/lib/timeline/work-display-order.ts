import type { BackendTimelineItem } from "../contracts/types";

export interface DisplayTurnSpan {
  opened: number;
  firstWork: number;
  ended: number;
}

export interface PickupBoundary {
  id: string;
  time: number;
}

export const displayScope = (epoch: number, context: string | null) => `${epoch}/${context}`;
export const displayTurn = (scope: string, turn: string) => `${scope}/${turn}`;
export const emptySpan = (): DisplayTurnSpan => ({ opened: Infinity, firstWork: Infinity, ended: Infinity });
const containsPickup = (span: DisplayTurnSpan, at: number) =>
  Math.min(span.opened, span.firstWork) <= at && at < span.ended;

function provesOpenTurn(spans: ReadonlyMap<string, DisplayTurnSpan> | undefined, at: number): string | null {
  if (spans === undefined) return null;
  const matches = Array.from(spans).filter(([, span]) =>
    Number.isFinite(span.ended) && containsPickup(span, at));
  return matches.length === 1 ? matches[0][0] : null;
}

export function matchingPickupTurn(
  scope: string, at: number, sequenced: string | null | undefined,
  spans: ReadonlyMap<string, DisplayTurnSpan> | undefined,
  live: { scope: string; turn: string | null; opened: number },
): { turn: string; steering: boolean } | null {
  const matching = sequenced ?? provesOpenTurn(spans, at);
  if (matching !== null) {
    const span = spans?.get(matching);
    if (span && span.ended <= at) return { turn: matching, steering: false };
    if (span && Number.isFinite(span.opened) && span.opened > at) return null;
    return { turn: matching, steering: true };
  }
  if (sequenced === undefined && live.turn !== null && scope === live.scope && live.opened <= at) {
    return { turn: live.turn, steering: true };
  }
  return null;
}

export const instant = (text: string | null | undefined) => Date.parse(text ?? "");

export function sameObservedReply(before: string, after: string): boolean {
  const normalized = (text: string) => text.replace(/\r\n?/g, "\n").normalize("NFC").trim();
  return before === after || normalized(before) === normalized(after);
}

export function isTimedWork(item: BackendTimelineItem): boolean {
  return item.kind === "agent_reasoning" || item.kind === "agent_code" ||
    item.kind === "code_output" || (item.kind === "agent_chat" && item.user_facing === false);
}

const DISPLAY_EVIDENCE_LIMIT = 512;
export function rememberDisplayFact<K, V>(facts: Map<K, V>, key: K, value: V): void {
  if (facts.has(key)) facts.delete(key);
  if (facts.size >= DISPLAY_EVIDENCE_LIMIT) {
    const oldest = facts.keys().next();
    if (!oldest.done) facts.delete(oldest.value);
  }
  facts.set(key, value);
}

export interface ObservedWorkStart {
  turn: string;
  block: string;
  started: number;
  revision: number;
}

export function firstObservedWorkAfter(
  work: Iterable<ObservedWorkStart>, turn: string, ended: number, pickup: number, revision?: number,
): string | null {
  let next: ObservedWorkStart | undefined;
  for (const candidate of work) {
    const later = ended < candidate.started ||
      (candidate.started === ended && revision !== undefined && revision < candidate.revision);
    if (candidate.turn === turn && later && candidate.started <= pickup &&
      (next === undefined || candidate.started < next.started)) next = candidate;
  }
  return next?.block ?? null;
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
  const currentWork = new Map<string, string>();
  for (const item of ordered) {
    for (const reply of moved.get(item.item_id) ?? []) {
      if (!isVisibleReply(reply)) continue;
      const targetBlock = nextWorkBlocks.get(reply.item_id);
      const target = (targetBlock ? currentWork.get(targetBlock) : undefined) ?? item.item_id;
      appendBeforePickup(insertions, target, reply);
    }
    if (item.kind === "inbound_chat" || isVisibleReply(item)) currentWork.clear();
    const identity = workIdentity(item.item_id);
    if (identity !== null && isTimedWork(item)) currentWork.set(identity, item.item_id);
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
