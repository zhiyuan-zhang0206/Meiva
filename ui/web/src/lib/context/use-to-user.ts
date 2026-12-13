// meiva:note
// The global SSE fold invalidates document queries on root file changes and reconnect. Explicit refresh, mount and window focus re-read the document and attachment stamps; attachments are not recursively watched. A changed attachment version refreshes its resource URL even when the Markdown text is unchanged.
// meiva:link ui/web/src/docs/frontend-state/shared-context/shared-context.md
"use client";

import { useQuery } from "@tanstack/react-query";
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
  const frozenChat = useFrozenChat();
  return useQuery({
    queryKey: ["ongoing", agentId],
    queryFn: ({ signal }) => client.getOngoing(agentId, signal),
    enabled: !frozenChat,
    staleTime: Infinity,
    retry: false,
    refetchOnMount: "always",
    refetchOnWindowFocus: "always",
  });
}
