// meiva:note
// The live conversation's workspace document: mount and window focus re-read it, and so does a
// change the Agent's Host reports while it is shown.
// meiva:link ui/web/src/docs/frontend-state/shared-context/shared-context.md
"use client";

import { skipToken, useQuery } from "@tanstack/react-query";
import type { AgentUuid, LiveWorkspaceDocumentKind } from "../contracts/types";
import type { LiveContinuationView } from "../transport/transport-context";

export function liveWorkspaceQueryKey(agent: AgentUuid | undefined, node: string | undefined) {
  return ["live-chat", "workspace-document", agent, node] as const;
}

export function useLiveWorkspaceDocument(conversation: Pick<LiveContinuationView, "agent" | "readDocument">, node: string, kind: LiveWorkspaceDocumentKind, shown: boolean) {
  const read = conversation.readDocument;
  return useQuery({
    queryKey: [...liveWorkspaceQueryKey(conversation.agent, node), kind],
    queryFn: shown && read ? ({ signal }) => read(kind, signal) : skipToken,
    retry: false,
    refetchOnMount: "always",
    refetchOnWindowFocus: "always",
  });
}
