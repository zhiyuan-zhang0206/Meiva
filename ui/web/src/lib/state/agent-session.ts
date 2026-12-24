import type { BrowserStorage } from "@/lib/browser/browser";

// meiva:note
// What this tab keeps per Agent: the composer's drafts and quotes, where the reader was in the
// messages, what they had expanded, and how the dock stood. It lives in the page's session storage,
// so it survives a switch and a reload. When that is refused it lives in this page's memory, so
// the loss comes at the next page load rather than at the next switch.
// meiva:link ui/web/src/docs/frontend-state/scroll-memory.md
const refused = new WeakMap<BrowserStorage, Map<string, string | null>>();

function refusedBy(session: BrowserStorage): Map<string, string | null> {
  const held = refused.get(session) ?? new Map<string, string | null>();
  refused.set(session, held);
  return held;
}

export function readSession(session: BrowserStorage, key: string): string | null {
  const held = refusedBy(session).get(key);
  if (held !== undefined) return held;
  const stored = session.read(key);
  return stored.state === "found" ? stored.value : null;
}

export function writeSession(session: BrowserStorage, key: string, value: string): boolean {
  if (session.write(key, value) === "stored") {
    refusedBy(session).delete(key);
    return true;
  }
  refusedBy(session).set(key, value);
  return false;
}

export function removeSession(session: BrowserStorage, key: string): void {
  if (session.remove(key) === "removed") refusedBy(session).delete(key);
  else refusedBy(session).set(key, null);
}

// meiva:note
// 64 Agents covers rotation among many while keeping each map small beside the 5 MiB storage
// quota. 7 days drops the records of a long-lived tab whose conversations have moved on.
export const AGENT_RECORDS_MAX = 64;
export const AGENT_RECORD_TTL_MS = 7 * 24 * 60 * 60 * 1000;
// meiva:note
// An unchanged record is rewritten only to keep its Agent from ageing out.
const REFRESH_MS = 60_000;

export interface AgentRecord {
  readonly savedAt: number;
}

type Fields = Readonly<Record<string, unknown>>;

function isFields(value: unknown): value is Fields {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

export interface AgentRecords<T extends AgentRecord> {
  read(session: BrowserStorage, agent: string, now: number): T | null;
  save(session: BrowserStorage, agent: string, record: T): void;
  remove(session: BrowserStorage, agent: string, now: number): void;
}

// meiva:note
// One bounded map from Agent to record under `key`. `parse` returns only the fields it knows of a
// stored object, or null for one that is not a record.
export function agentRecords<T extends AgentRecord>(key: string, parse: (raw: Fields) => T | null): AgentRecords<T> {
  const load = (session: BrowserStorage, now: number): Map<string, T> => {
    const records = new Map<string, T>();
    let stored: unknown;
    try {
      stored = JSON.parse(readSession(session, key) ?? "null");
    } catch {
      return records;
    }
    if (!isFields(stored)) return records;
    for (const [agent, raw] of Object.entries(stored)) {
      const record = isFields(raw) ? parse(raw) : null;
      if (record && now - record.savedAt <= AGENT_RECORD_TTL_MS) records.set(agent, record);
    }
    return records;
  };
  return {
    read: (session, agent, now) => load(session, now).get(agent) ?? null,
    save: (session, agent, value) => {
      const record = isFields(value) ? parse(value) : null;
      if (!record) return;
      const records = load(session, record.savedAt);
      const previous = records.get(agent);
      if (previous && record.savedAt - previous.savedAt < REFRESH_MS &&
          JSON.stringify({ ...previous, savedAt: record.savedAt }) === JSON.stringify(record)) return;
      records.set(agent, record);
      const newest = [...records].sort(([, a], [, b]) => b.savedAt - a.savedAt).slice(0, AGENT_RECORDS_MAX);
      writeSession(session, key, JSON.stringify(Object.fromEntries(newest)));
    },
    remove: (session, agent, now) => {
      const records = load(session, now);
      if (!records.delete(agent)) return;
      if (records.size === 0) removeSession(session, key);
      else writeSession(session, key, JSON.stringify(Object.fromEntries(records)));
    },
  };
}
