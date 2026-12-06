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
