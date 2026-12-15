import { useCallback, useEffect, useRef, useState } from "react";

import type { AgentUuid, LiveChatViewChange } from "@/lib/contracts/types";
import { useDocumentVisible } from "@/lib/layout/use-document-visible";
import type { LiveChatAgent } from "@/lib/transport/frozen-chat/live-wire";

export function useLiveReadState(
  row: LiveChatAgent | undefined,
  observedPublication: string | null,
  update: (agent: AgentUuid, change: LiveChatViewChange) => Promise<void>,
) {
  const visible = useDocumentVisible();
  const scope = row && `${row.agent}:${row.node}:${row.generation}`;
  const [reading, setReading] = useState<string>();
  const attempt = useRef<{
    scope: string;
    entryRevision: string | null;
    entered: boolean;
    cursor: string;
  } | null>(null);
  const onReadingTail = useCallback((atTail: boolean) => {
    setReading((current) => atTail ? scope : current === scope ? undefined : current);
  }, [scope]);

  useEffect(() => {
    if (attempt.current?.scope !== scope) attempt.current = null;
    if (!row || !scope || !row.chat_view) return;
    const revision = row.chat_view.manual_unread_revision;
    const active = attempt.current ??= { scope, entryRevision: revision, entered: false, cursor: "0" };
    if (!visible || reading !== scope) return;
    if (!active.entered && row.capabilities.clear_chat_unread && revision !== null &&
        active.entryRevision === revision) {
      void update(row.agent, { action: "clear_chat_unread", observed_revision: revision }).catch(() => {
        active.entered = false;
      });
    }
    active.entered = true;
    if (row.capabilities.advance_chat_seen && observedPublication !== null &&
        BigInt(observedPublication) > BigInt(row.chat_view.seen_id) &&
        BigInt(observedPublication) > BigInt(active.cursor)) {
      active.cursor = observedPublication;
      void update(row.agent, { action: "advance_chat_seen", up_to_id: observedPublication }).catch(() => {
        if (active.cursor === observedPublication) active.cursor = "0";
      });
    }
  }, [observedPublication, reading, row, scope, update, visible]);

  return onReadingTail;
}
