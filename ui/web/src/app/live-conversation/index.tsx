"use client";

import { useQuery } from "@tanstack/react-query";
import { useState, type ReactNode } from "react";

import { useStore } from "@/lib/state/store";
import type { LiveChatClient } from "@/lib/transport/frozen-chat/live";
import type { PendingSendIO } from "@/lib/transport/api";
import { LiveContinuationProvider } from "@/lib/transport/transport-context";

import { useLiveConversation } from "./view";

export function ArchivedLiveChat({ children, client, getJournal }: {
  readonly children: ReactNode;
  readonly client: LiveChatClient;
  readonly getJournal: () => PendingSendIO | null;
}) {
  const [journal] = useState(getJournal);
  const roster = useQuery({
    queryKey: ["signed-alias-live", "roster"],
    queryFn: ({ signal }) => client.roster(signal),
    refetchInterval: 5_000,
    retry: false,
  });
  const selected = useStore((state) => state.activeId);
  const continuing = selected === null || !roster.isSuccess || !roster.isFetchedAfterMount ? undefined
    : roster.data.find((row) => row.alias === String(selected));
  const continuation = useLiveConversation(continuing, client, journal);
  return (
    <LiveContinuationProvider value={continuing?.alias == null ? undefined : { ...continuation, alias: continuing.alias }}>
      {children}
    </LiveContinuationProvider>
  );
}
