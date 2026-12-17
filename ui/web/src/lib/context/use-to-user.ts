// meiva:note
// The live conversation's workspace document: mount and window focus re-read it, and while it is
// shown it is polled until the node refuses it for good.
// meiva:link ui/web/src/docs/frontend-state/shared-context/shared-context.md
"use client";

import { skipToken, useQuery } from "@tanstack/react-query";
import type { AgentUuid, LiveWorkspaceDocumentKind } from "../contracts/types";
import { ApiError } from "../transport/api";
import type { LiveContinuationView } from "../transport/transport-context";

export function liveWorkspaceQueryKey(agent: AgentUuid | undefined, node: string | undefined, generation: number | undefined) {
  return ["live-chat", "workspace-document", agent, node, generation] as const;
}

export function useLiveWorkspaceDocument(conversation: Pick<LiveContinuationView, "agent" | "generation" | "readDocument">, node: string, kind: LiveWorkspaceDocumentKind, shown: boolean) {
  const read = conversation.readDocument;
  return useQuery({
    queryKey: [...liveWorkspaceQueryKey(conversation.agent, node, conversation.generation), kind],
    queryFn: shown && read ? ({ signal }) => read(kind, signal) : skipToken,
    retry: false,
    refetchOnMount: "always",
    refetchOnWindowFocus: "always",
    refetchInterval: ({ state }) => shown && read !== undefined &&
      !(state.error instanceof ApiError && !state.error.retryable) ? 5_000 : false,
  });
}
