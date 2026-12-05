import { useCallback, useEffect, useState, useSyncExternalStore } from "react";
import type { RuntimeTimelinePool } from "@/lib/timeline/runtime-timeline-pool";

// meiva:link ui/web/src/docs/frontend-state/timeline-cache.md
const PREWARM_HANDOFF_MS = 300;

type TimelineReadiness = Pick<RuntimeTimelinePool, "subscribeView" | "getView" | "isPrewarming">;

export function useConversationAgent(selectedId: number | null, pool: TimelineReadiness | null): number | null {
  const subscribe = useCallback(
    (notify: () => void) => pool?.subscribeView(selectedId, notify) ?? (() => undefined),
    [pool, selectedId],
  );
  const getSelectedReady = useCallback(() => pool?.getView(selectedId).ready ?? false, [pool, selectedId]);
  const selectedReady = useSyncExternalStore(subscribe, getSelectedReady, getSelectedReady);
  const [view, setView] = useState({ selectedId, agentId: selectedId });
  const holding = view.agentId !== selectedId && !selectedReady &&
    pool?.isPrewarming(selectedId) === true && pool.getView(view.agentId).ready;
  const agentId = holding ? view.agentId : selectedId;
  if (view.selectedId !== selectedId || view.agentId !== agentId) {
    setView({ selectedId, agentId });
  }

  useEffect(() => {
    if (!holding) return;
    const timeout = window.setTimeout(() => {
      setView((current) => current.selectedId === selectedId ? { selectedId, agentId: selectedId } : current);
    }, PREWARM_HANDOFF_MS);
    return () => window.clearTimeout(timeout);
  }, [holding, selectedId]);

  return agentId;
}
