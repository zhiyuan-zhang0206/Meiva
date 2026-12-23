import type { Restored, RestoredSend } from "@/lib/state/local-sends";

/** What the composer holds now, as far as taking a returned message back out is concerned. */
export interface DraftNow {
  readonly text: string;
  readonly quoteText: string | null;
  readonly attachmentKeys: readonly string[];
}

const join = (parts: readonly string[]): string => parts.filter(Boolean).join("\n");

const sameKeys = (left: readonly string[], right: readonly string[]): boolean =>
  left.length === right.length && left.every((key, index) => key === right[index]);

/** The draft with failed sends put back ahead of what was written since, in the order sent. */
export function restoredDraft(
  record: Restored | undefined,
  current: string,
  added: readonly RestoredSend[],
): { draft: string; entries: readonly RestoredSend[]; rest: string } {
  const earlier = record?.entries ?? [];
  const prefix = join(earlier.map((entry) => entry.text));
  // Earlier returns that were edited since are now ordinary draft text.
  const kept = current.startsWith(prefix) ? prefix : "";
  const rest = current.slice(kept.length).replace(/^\n/, "");
  const entries = kept || !prefix ? [...earlier, ...added] : added;
  return { draft: join([...entries.map((entry) => entry.text), rest]), entries, rest };
}

/**
 * The ID to send `now` under: a returned message sent again unchanged keeps its own, so a host
 * that did take it the first time answers with that message instead of storing a second one.
 */
export function returnedId(record: Restored | undefined, now: DraftNow): string | null {
  if (record?.entries.length !== 1) return null;
  const [entry] = record.entries;
  const unchanged = entry.asSent && now.text.trim() === entry.text.trim() && now.quoteText === record.quoteText &&
    sameKeys(now.attachmentKeys, entry.attachmentKeys);
  return unchanged ? entry.id : null;
}

/**
 * The record once the host turns out to hold the messages `ids`, and what to take out of the
 * composer. An edited draft stays as it is.
 */
export function retractedDraft(
  record: Restored,
  now: DraftNow,
  ids: ReadonlySet<string>,
): { record: Restored; removed: readonly RestoredSend[] } {
  const entries = record.entries.filter((entry) => !ids.has(entry.id));
  const untouched = now.text === record.draft && now.quoteText === record.quoteText &&
    sameKeys(now.attachmentKeys, record.attachmentKeys);
  if (!untouched) return { record: { ...record, entries }, removed: [] };
  const removed = record.entries.filter((entry) => ids.has(entry.id));
  const keys = new Set(removed.flatMap((entry) => entry.attachmentKeys));
  return {
    removed,
    record: {
      entries,
      rest: record.rest,
      draft: join([...entries.map((entry) => entry.text), record.rest]),
      quoteText: removed.some((entry) => entry.setQuote) ? null : record.quoteText,
      attachmentKeys: record.attachmentKeys.filter((key) => !keys.has(key)),
    },
  };
}
