"use client";

import { useQuery } from "@tanstack/react-query";
import { useState, type ReactNode } from "react";

import { liveConversationLabel } from "@/lib/contracts/types";
import { useStore } from "@/lib/state/store";
import type { LiveChatClient } from "@/lib/transport/frozen-chat/live";
import type { PendingSendIO } from "@/lib/transport/api";
import { LiveChatViewProvider } from "@/lib/transport/transport-context";

import { useLiveConversation } from "./view";

export function LiveChat({ children, client, getJournal }: {
  readonly children: ReactNode;
  readonly client: LiveChatClient;
  readonly getJournal: () => PendingSendIO | null;
}) {
  const [journal] = useState(getJournal);
  const roster = useQuery({
    queryKey: ["live-chat", "roster"],
    queryFn: ({ signal }) => client.roster(signal),
    refetchInterval: 5_000,
    retry: false,
  });
  const selected = useStore((state) => state.activeId);
  const agents = roster.isSuccess && roster.isFetchedAfterMount ? roster.data : [];
  const continuing = agents.find((row) =>
    typeof selected === "number" ? row.alias === String(selected) : row.agent === selected);
  const continuation = useLiveConversation(continuing, client, journal);
  return (
    <LiveChatViewProvider value={{
      agents, loading: roster.isPending, failed: roster.isError,
      continuation: selected === null || continuing === undefined ? undefined : {
        ...continuation, address: selected, agent: continuing.agent, generation: continuing.generation,
        label: continuing.alias === null ? liveConversationLabel(continuing) : `Agent ${liveConversationLabel(continuing)}`,
        inspector: continuing,
        readDocument: (kind, signal) => client.workspaceDocument(continuing, kind, signal),
      },
    }}>
      {children}
    </LiveChatViewProvider>
  );
}
