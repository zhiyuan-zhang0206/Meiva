import type { HttpTransport, KeySource, PagePort } from "./transport";

export function systemKeySource(): KeySource {
  return {
    randomUUID: typeof crypto.randomUUID === "function" ? () => crypto.randomUUID() : null,
    getRandomValues: (bytes) => crypto.getRandomValues(bytes),
  };
}

export function systemWallNow(): number {
  return Date.now();
}

export function systemHttpTransport(): HttpTransport {
  return { fetch: (url, init) => fetch(url, init) };
}

export function systemPagePort(): PagePort {
  return {
    get page() {
      return document;
    },
    diagnostics: {
      warn: (message) => {
        console.warn(message);
      },
      error: (message, cause) => {
        console.error(message, cause);
      },
    },
  };
}

export function browserSendJournal(): PendingSendIO | null {
  try {
    return { storage: window.sessionStorage, subtle: crypto.subtle };
  } catch {
    return null;
  }
}

const STORAGE_KEY = "meiva-node.pending-operator-send.v1";
const KEY = /^node-send-v[12]:[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;
const SHA256 = /^[0-9a-f]{64}$/;

export interface PendingSend {
  readonly key: string;
  readonly digest: string;
}

export interface PendingSendIO {
  readonly storage: Pick<Storage, "getItem" | "setItem">;
  readonly subtle: Pick<SubtleCrypto, "digest">;
}

function isPendingSend(value: unknown): value is [string, PendingSend] {
  if (!Array.isArray(value) || value.length !== 2) return false;
  const agent: unknown = value[0];
  const stamp: unknown = value[1];
  return typeof agent === "string" && agent.length > 0 && typeof stamp === "object" && stamp !== null &&
    "key" in stamp && typeof stamp.key === "string" && KEY.test(stamp.key) &&
    "digest" in stamp && typeof stamp.digest === "string" && SHA256.test(stamp.digest);
}

export function loadPendingSends(storage: Pick<Storage, "getItem">): Map<string, PendingSend> {
  const entries: unknown = JSON.parse(storage.getItem(STORAGE_KEY) ?? "[]");
  if (!Array.isArray(entries) || !entries.every(isPendingSend)) throw new Error("Invalid Node send journal");
  const journal = new Map(entries);
  if (journal.size !== entries.length) throw new Error("Duplicate Node send journal entry");
  return journal;
}

export function storePendingSends(storage: Pick<Storage, "setItem">, journal: ReadonlyMap<string, PendingSend>) {
  storage.setItem(STORAGE_KEY, JSON.stringify(
    Array.from(journal, ([agent, { key, digest }]) => [agent, { key, digest }]),
  ));
}

export async function hashPendingContent(subtle: PendingSendIO["subtle"], key: string, content: string): Promise<string> {
  const hash = await subtle.digest("SHA-256", new TextEncoder().encode(`${key}\0${content}`));
  return Array.from(new Uint8Array(hash), (byte) => byte.toString(16).padStart(2, "0")).join("");
}
