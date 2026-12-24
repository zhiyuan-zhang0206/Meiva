import type { BrowserStorage } from "@/lib/browser/browser";
import { agentRecords, type AgentRecord } from "@/lib/state/agent-session";
import { isDisplayOnlyItemId } from "@/lib/timeline/timeline";

// meiva:note
// Bounds on the older pages read to find a saved row, or the first unread one. The page and item
// bounds hold for a row whose position is unknown. A row with a `seq` is read back to
// however far it lies, and the time bound then runs from the last page that arrived.
// meiva:link ui/web/src/docs/frontend-components/timeline-view/sticky-scroll.md
export const RELOAD_RESTORE_MAX_OLDER_PAGES = 5;
export const RELOAD_RESTORE_MAX_OLDER_ITEMS = 250;
export const RELOAD_RESTORE_SEARCH_TIMEOUT_MS = 10_000;

export interface ReloadReadingBookmark extends AgentRecord {
  readonly readingLocator?: string;
  readonly seq?: string;
  readonly itemId: string;
  readonly rank: number;
  readonly turn?: true;
  readonly viewportTop: number;
  readonly scrollTop: number;
}

export type ReloadRestoreConfig =
  | { readonly state: "disabled" }
  | { readonly state: "loading" }
  | {
      readonly state: "enabled";
      readonly session: BrowserStorage;
      readonly now: () => number;
    };

const isFiniteNumber = (value: unknown): value is number => typeof value === "number" && Number.isFinite(value);

function parseBookmark(raw: Readonly<Record<string, unknown>>): ReloadReadingBookmark | null {
  const { itemId, rank, turn, readingLocator, seq, viewportTop, scrollTop, savedAt } = raw;
  if (typeof itemId !== "string" || itemId.length === 0 || isDisplayOnlyItemId(itemId)) return null;
  if (!isFiniteNumber(rank) || !Number.isInteger(rank) || rank < 0) return null;
  if (!isFiniteNumber(viewportTop) || !isFiniteNumber(scrollTop) || scrollTop < 0 || !isFiniteNumber(savedAt)) return null;
  if (readingLocator !== undefined && (typeof readingLocator !== "string" || readingLocator.length === 0)) return null;
  if (seq !== undefined && (typeof seq !== "string" || !/^\d+$/.test(seq))) return null;
  if (turn !== undefined && turn !== true) return null;
  return {
    itemId, rank, viewportTop, scrollTop, savedAt,
    ...(turn ? { turn } : {}),
    ...(readingLocator ? { readingLocator } : {}),
    ...(seq ? { seq } : {}),
  };
}

export const RELOAD_BOOKMARKS_STORAGE_KEY = "meiva.timeline.reading-bookmarks.v1";
export const readingBookmarks = agentRecords(RELOAD_BOOKMARKS_STORAGE_KEY, parseBookmark);

// meiva:note
// The turns and cards a reader has opened or closed by hand, oldest choice first. The bound is on
// what is stored: 64 Agents at 200 choices each stay under about 1 MiB.
const EXPANSION_CHOICES_MAX = 200;

type Choices = readonly (readonly [id: string, expanded: boolean])[];

export interface ReadingExpansion extends AgentRecord {
  readonly items: Choices;
  readonly turns: Choices;
}

const isChoice = (entry: unknown): entry is Choices[number] =>
  Array.isArray(entry) && typeof entry[0] === "string" && typeof entry[1] === "boolean";

function parseChoices(raw: unknown): Choices | null {
  return Array.isArray(raw) && raw.every(isChoice) ? raw.slice(-EXPANSION_CHOICES_MAX) : null;
}

export const readingExpansions = agentRecords<ReadingExpansion>("meiva.timeline.expansions.v1", (raw) => {
  const items = parseChoices(raw.items);
  const turns = parseChoices(raw.turns);
  return items && turns && isFiniteNumber(raw.savedAt) ? { items, turns, savedAt: raw.savedAt } : null;
});
