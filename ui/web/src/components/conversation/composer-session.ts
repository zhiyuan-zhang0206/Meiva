import type { ChatQuote, ConversationAddress } from "@/lib/contracts/types";
import { isChatQuote } from "@/lib/transport/host/live";
// meiva:note
// One session owner retains the composer's drafts and quotes: the page's session storage when it has it, and this page view's memory when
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
export interface SendAttempt {
  signature: string;
  clientMessageId: string;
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

export function writeSession(session: BrowserStorage, key: string, value: string): boolean {
  const written = session.write(key, value);
  if (written === "stored") {
    memorySession.delete(key);
    return true;
  }
  memorySession.set(key, value);
  return false;
}

export function removeSession(session: BrowserStorage, key: string): void {
  const removed = session.remove(key);
  if (removed === "removed") {
    memorySession.delete(key);
    return;
  }
  memorySession.set(key, null);
}

// meiva:note
// `mintClientMessageId` is the transport's own key source: a message id has to survive a retry of
// the same attempt, and which origin can mint one (crypto.randomUUID, or random bytes on plain
// HTTP) is the transport's business, not a component's.
export function resolveSendAttempt(
  current: SendAttempt | null,
  content: string,
  fileIds: string[],
  mintClientMessageId: () => string,
  quote?: ChatQuote,
): SendAttempt {
  const signature = JSON.stringify(quote ? [content, fileIds, quote] : [content, fileIds]);
  return current?.signature === signature
    ? current
    : {
        signature,
        clientMessageId: mintClientMessageId(),
        content,
        fileIds: [...fileIds],
        ...(quote ? { quote } : {}),
      };
}
