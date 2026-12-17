"use client";

import { useEffect } from "react";
import { useDocumentVisible } from "../layout/use-document-visible";
import { useStore } from "../state/store";

// meiva:note
// The agent whose conversation is open in a visible page: its sidebar row shows no unread dot
// while the reader is in it. A hidden page reads nothing.
// meiva:link ui/web/src/docs/frontend-components/agent-sidebar.md
export function useReadingAgent(agentId: number | null): void {
  const visible = useDocumentVisible();
  const setReadingAgentId = useStore((state) => state.setReadingAgentId);
  const open = agentId !== null && visible;
  useEffect(() => {
    setReadingAgentId(open ? agentId : null);
    return () => setReadingAgentId(null);
  }, [agentId, open, setReadingAgentId]);
}
