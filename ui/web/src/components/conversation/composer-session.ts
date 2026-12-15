import type { ChatQuote, ConversationAddress } from "@/lib/contracts/types";
import { isChatQuote } from "@/lib/contracts/types";
// meiva:note
// One session owner retains the composer's drafts, submit identity, and active upload
// batch: the page's session storage when it has it, and this page view's memory when
// it does not, so a refused storage costs the draft at the next visit rather than the
// draft now.
// meiva:link ui/web/src/docs/frontend-components/frontend-components.md

import type { BrowserStorage } from "@/lib/browser/browser";

export const quoteKey = (id: ConversationAddress) => `composer-quote-${id}`;

export function readQuote(session: BrowserStorage, agentId: ConversationAddress): ChatQuote | null {
  try {
    const value: unknown = JSON.parse(readSession(session, quoteKey(agentId)) ?? "null");
    return isChatQuote(value) && value.source_agent_id === agentId ? value : null;
  } catch { return null; }
}

export const draftKey = (id: ConversationAddress) => `composer-draft-${id}`;
export const sendAttemptKey = (id: number) => `composer-send-attempt-${id}`;
export const activeUploadBatchKey = (id: number) => `composer-upload-batch-${id}`;

export interface SendAttempt {
  signature: string;
  clientMessageId: string;
  agentId: number | null;
  content: string;
  fileIds: string[];
  quote?: ChatQuote;
}

export function isAttempt(attempt: SendAttempt | null, clientMessageId: string): boolean {
  return attempt?.clientMessageId === clientMessageId;
}

const memorySession = new Map<string, string | null>();

export function readSession(session: BrowserStorage, key: string): string | null {
  if (memorySession.has(key)) return memorySession.get(key) ?? null;
  const stored = session.read(key);
  switch (stored.state) {
    case "found":
      return stored.value;
    case "absent":
      return null;
    case "unavailable":
      return null;
  }
}

export function writeSession(session: BrowserStorage, key: string, value: string): void {
  const written = session.write(key, value);
  if (written === "stored") {
    memorySession.delete(key);
    return;
  }
  memorySession.set(key, value);
}

export function removeSession(session: BrowserStorage, key: string): void {
  const removed = session.remove(key);
  if (removed === "removed") {
    memorySession.delete(key);
    return;
  }
  memorySession.set(key, null);
}

export function readActiveUploadBatch(session: BrowserStorage, agentId: number): string | null {
  const raw = readSession(session, activeUploadBatchKey(agentId));
  return raw !== null && /^[0-9a-f]{32}$/.test(raw) ? raw : null;
}

export function writeActiveUploadBatch(
  session: BrowserStorage,
  agentId: number,
  batchId: string,
): void {
  writeSession(session, activeUploadBatchKey(agentId), batchId);
}

export function clearActiveUploadBatch(session: BrowserStorage, agentId: number): void {
  removeSession(session, activeUploadBatchKey(agentId));
}

// meiva:note
// A stored attempt is a plain JSON value until this proves its shape — every field `SendAttempt`
// declares, `agentId` included — so the reader returns a value it has checked rather than a cast of
// one it has not.
function isSendAttempt(value: unknown): value is SendAttempt {
  return (
    typeof value === "object" &&
    value !== null &&
    "signature" in value &&
    typeof value.signature === "string" &&
    "clientMessageId" in value &&
    typeof value.clientMessageId === "string" &&
    "agentId" in value &&
    (typeof value.agentId === "number" || value.agentId === null) &&
    "content" in value &&
    typeof value.content === "string" &&
    "fileIds" in value &&
    Array.isArray(value.fileIds) &&
    value.fileIds.every((id) => typeof id === "string") &&
    (!("quote" in value) || value.quote === undefined || isChatQuote(value.quote))
  );
}

export function readSendAttempt(session: BrowserStorage, agentId: number): SendAttempt | null {
  try {
    const parsed: unknown = JSON.parse(readSession(session, sendAttemptKey(agentId)) ?? "null");
    return isSendAttempt(parsed) ? parsed : null;
  } catch {
    return null;
  }
}

// meiva:note
// `mintClientMessageId` is the transport's own key source: a message id has to survive a retry of
// the same attempt, and which origin can mint one (crypto.randomUUID, or random bytes on plain
// HTTP) is the transport's business, not a component's.
export function resolveSendAttempt(
  session: BrowserStorage,
  current: SendAttempt | null,
  sendingAgentId: number | null,
  content: string,
  fileIds: string[],
  mintClientMessageId: () => string,
  quote?: ChatQuote,
): SendAttempt {
  const signature = JSON.stringify(quote ? [sendingAgentId, content, fileIds, quote] : [sendingAgentId, content, fileIds]);
  let candidate = current;
  if (candidate?.signature !== signature && sendingAgentId != null) {
    const persisted = readSendAttempt(session, sendingAgentId);
    candidate = persisted?.signature === signature ? persisted : null;
  }
  return candidate?.signature === signature
    ? candidate
    : {
        signature,
        clientMessageId: mintClientMessageId(),
        agentId: sendingAgentId,
        content,
        fileIds: [...fileIds],
        ...(quote ? { quote } : {}),
      };
}
