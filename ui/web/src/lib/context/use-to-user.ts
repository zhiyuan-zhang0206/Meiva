// meiva:note
// The global SSE fold invalidates document queries on root file changes and reconnect. Explicit refresh, mount and window focus re-read the document and attachment stamps; attachments are not recursively watched. A changed attachment version refreshes its resource URL even when the Markdown text is unchanged.
// meiva:link ui/web/src/docs/frontend-state/shared-context/shared-context.md
"use client";

import { skipToken, useQuery } from "@tanstack/react-query";
import type { AgentUuid, LiveWorkspaceDocumentKind } from "../contracts/types";
import { ApiError } from "../transport/api";
import type { LiveContinuationView } from "../transport/transport-context";
import { useApi, useFrozenChat } from "../transport/transport-context";

export function useToUser(agentId: number | null, files: string[] = []) {
  const client = useApi();
  const frozenChat = useFrozenChat();
  return useQuery({
    queryKey: files.length ? ["to-user", agentId, ...files] : ["to-user", agentId],
    queryFn: ({ signal }) => {
      if (agentId == null) throw new Error("To user requires an agent");
      return client.getToUser(agentId, signal, files);
    },
    enabled: agentId != null && (!frozenChat || files.length === 0),
    staleTime: Infinity,
    retry: false,
    refetchOnMount: "always",
    refetchOnWindowFocus: "always",
  });
}

export function useOngoing(agentId: number) {
  const client = useApi();
  return useQuery({
    queryKey: ["ongoing", agentId],
    queryFn: ({ signal }) => client.getOngoing(agentId, signal),
    staleTime: Infinity,
    retry: false,
    refetchOnMount: "always",
    refetchOnWindowFocus: "always",
  });
}


export function liveWorkspaceQueryKey(agent: AgentUuid | undefined, node: string | undefined, generation: number | undefined) {
  return ["live-chat", "workspace-document", agent, node, generation] as const;
}

export function useLiveWorkspaceDocument(conversation: Pick<LiveContinuationView, "agent" | "generation" | "readDocument">, node: string, kind: LiveWorkspaceDocumentKind, shown: boolean) {
  const read = conversation.readDocument;
  return useQuery({
    queryKey: [...liveWorkspaceQueryKey(conversation.agent, node, conversation.generation), kind],
    queryFn: shown ? ({ signal }) => read(kind, signal) : skipToken,
    gcTime: 0,
    retry: false,
    refetchOnMount: "always",
    refetchOnWindowFocus: "always",
    // Edits made in the workspace can occur without a Chat event. Sample only the open document.
    refetchInterval: ({ state }) => shown &&
      !(state.error instanceof ApiError && !state.error.retryable) ? 5_000 : false,
  });
}
