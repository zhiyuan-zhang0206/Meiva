import { useCallback, useEffect, useRef, useState } from "react";

import { isExternalAgent, type AgentUuid, type LiveChatViewChange } from "@/lib/contracts/types";
import { useDocumentVisible } from "@/lib/layout/use-document-visible";
import type { LiveChatAgent } from "@/lib/transport/frozen-chat/live-wire";

export function useLiveReadState(
  row: LiveChatAgent | undefined,
  observedPublication: string | null,
  update: (agent: AgentUuid, change: LiveChatViewChange) => Promise<void>,
  observedDisplayId?: number | null,
  markDisplaysRead?: (agent: AgentUuid, upToDisplayId?: number) => Promise<void>,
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
  const displayReadAttempt = useRef<{ scope: string; key: string } | null>(null);
  const onReadingTail = useCallback((atTail: boolean) => {
    setReading((current) => atTail ? scope : current === scope ? undefined : current);
  }, [scope]);

  useEffect(() => {
    if (attempt.current?.scope !== scope) attempt.current = null;
    if (displayReadAttempt.current?.scope !== scope) displayReadAttempt.current = null;
    if (!row || !scope) return;
    if (visible && reading === scope && markDisplaysRead &&
        (isExternalAgent(row) || row.capabilities.mark_displays_read === true) &&
        row.capabilities.mark_displays_read !== false && (row.unread_count ?? 0) > 0) {
      const displayKey = `${row.unread_count}:${observedDisplayId ?? ""}`;
      if (displayReadAttempt.current?.key !== displayKey) {
        const nextAttempt = { scope, key: displayKey };
        displayReadAttempt.current = nextAttempt;
        void markDisplaysRead(row.agent, observedDisplayId ?? undefined).catch(() => {
          if (displayReadAttempt.current === nextAttempt) displayReadAttempt.current = null;
        });
      }
    }
    if (!row.chat_view) return;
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
  }, [markDisplaysRead, observedDisplayId, observedPublication, reading, row, scope, update, visible]);

  return onReadingTail;
}
