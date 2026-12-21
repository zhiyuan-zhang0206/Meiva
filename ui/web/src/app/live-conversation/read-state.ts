import { useCallback, useEffect, useRef, useState } from "react";

import type { AgentUuid, LiveChatViewChange } from "@/lib/contracts/types";
import {
  type DocumentViewingSource,
  useDocumentViewing,
} from "@/lib/layout/use-document-viewing";
import type { LiveChatAgent } from "@/lib/transport/host/live-wire";

export function useLiveReadState(
  row: LiveChatAgent | undefined,
  observedPublication: string | null,
  update: (agent: AgentUuid, change: LiveChatViewChange) => Promise<void>,
  viewingSource?: DocumentViewingSource,
  isManualClearAttempted?: (agent: AgentUuid, revision: string) => boolean,
) {
  const viewing = useDocumentViewing(viewingSource);
  const scope = row && `${row.agent}:${row.node}`;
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
    if (!viewing || reading !== scope) return;
    if (!active.entered && row.capabilities.clear_chat_unread && revision !== null &&
        active.entryRevision === revision &&
        !isManualClearAttempted?.(row.agent, revision)) {
      void update(row.agent, { action: "clear_chat_unread", observed_revision: revision }).catch(() => {
        // Keep active.entered true so an optimistic rollback re-render cannot loop retries.
      });
    }
    active.entered = true;
    if (row.capabilities.advance_chat_seen && observedPublication !== null &&
        BigInt(observedPublication) > BigInt(row.chat_view.seen_seq) &&
        BigInt(observedPublication) > BigInt(active.cursor)) {
      active.cursor = observedPublication;
      void update(row.agent, { action: "advance_chat_seen", up_to_seq: observedPublication }).catch(() => {
        // Keep active.cursor at the failed seq so an optimistic rollback re-render cannot loop retries.
      });
    }
  }, [isManualClearAttempted, observedPublication, reading, row, scope, update, viewing]);

  return onReadingTail;
}
