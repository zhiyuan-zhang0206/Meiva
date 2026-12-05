import { useEffect, useState, type ReactNode } from "react";

// meiva:link ui/web/src/docs/frontend-state/timeline-cache.md
const PREWARM_HANDOFF_MS = 300;

interface Props {
  agentId: number | null;
  ready: boolean;
  prewarming: boolean;
  children: ReactNode;
}

export function TimelineHandoff({ agentId, ready, prewarming, children }: Props) {
  const [presented, setPresented] = useState({ agentId, ready, children });
  const [selection, setSelection] = useState({ agentId, expired: false });
  if (selection.agentId !== agentId) {
    setSelection({ agentId, expired: false });
  }

  const holding = prewarming && !ready && presented.ready &&
    presented.agentId !== agentId && !(selection.agentId === agentId && selection.expired);
  if (!holding && (presented.agentId !== agentId || presented.ready !== ready || presented.children !== children)) {
    setPresented({ agentId, ready, children });
  }

  useEffect(() => {
    if (!holding) return;
    const timeout = window.setTimeout(() => {
      setSelection((current) => current.agentId === agentId ? { agentId, expired: true } : current);
    }, PREWARM_HANDOFF_MS);
    return () => window.clearTimeout(timeout);
  }, [agentId, holding]);

  return <div className="contents" inert={holding}>{holding ? presented.children : children}</div>;
}
