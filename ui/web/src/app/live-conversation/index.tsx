"use client";

import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useTranslations } from "next-intl";
import { useCallback, useMemo, useRef, useState, type ReactNode } from "react";

import { liveConversationLabel, type AgentUuid, type LiveChatViewChange } from "@/lib/contracts/types";
import { useStore } from "@/lib/state/store";
import type { LiveChatClient } from "@/lib/transport/frozen-chat/live";
import type { LiveChatAgent } from "@/lib/transport/frozen-chat/live-wire";
import type { PendingSendIO } from "@/lib/transport/api";
import { LiveChatViewProvider, useApi, type LiveWorkspaceFile } from "@/lib/transport/transport-context";

import { useLiveReadState } from "./read-state";
import { useLiveConversation } from "./view";

const EMPTY_ROSTER: readonly LiveChatAgent[] = [];

export function LiveChat({ children, client, getJournal }: {
  readonly children: ReactNode;
  readonly client: LiveChatClient;
  readonly getJournal: () => PendingSendIO | null;
}) {
  const [journal] = useState(getJournal);
  const queryClient = useQueryClient();
  const t = useTranslations("agentRow");
  const viewAttempts = useRef(new Map<string, { fingerprint: string; key: string }>());
  const { newOperationKey } = useApi();
  const roster = useQuery({
    queryKey: ["live-chat", "roster"],
    queryFn: ({ signal }) => client.roster(signal),
    refetchInterval: 5_000,
    retry: false,
  });
  const selected = useStore((state) => state.activeId);
  const agents = roster.isSuccess && roster.isFetchedAfterMount ? roster.data : EMPTY_ROSTER;
  const continuing = agents.find((row) =>
    typeof selected === "number" ? row.alias === String(selected) : row.agent === selected);
  const [files, setFiles] = useState<ReadonlyMap<string, LiveWorkspaceFile>>(() => new Map());
  const fileScope = continuing === undefined ? undefined : `${continuing.agent}:${continuing.node}:${continuing.generation}`;
  const workspace = useMemo(() => continuing?.capabilities.workspace_files === true ? client.workspace(continuing) : undefined, [client, continuing]);
  const attachmentUploads = useMemo(() => continuing?.capabilities.attachments === true && journal !== null ? client.attachmentUploads(continuing, journal.subtle) : undefined, [client, continuing, journal]);
  const readAttachment = useMemo(() => continuing?.capabilities.attachments === true
    ? (id: string, signal: AbortSignal) => client.readAttachment(continuing, id, signal)
    : undefined, [client, continuing]);
  const continuation = useLiveConversation(continuing, client, journal);
  const updateView = useCallback(async (agent: AgentUuid, change: LiveChatViewChange) => {
    const row = agents.find((candidate) => candidate.agent === agent);
    if (!row) throw new Error("The Chat view is unavailable.");
    const target = `${agent}:${row.node}:${row.generation}:${change.action}`;
    const fingerprint = JSON.stringify(change);
    const pending = viewAttempts.current.get(target);
    const current = pending?.fingerprint === fingerprint ? pending : { fingerprint, key: newOperationKey() };
    viewAttempts.current.set(target, current);
    await client.changeChatView(row, change, current.key);
    if (viewAttempts.current.get(target) === current) viewAttempts.current.delete(target);
    await queryClient.invalidateQueries({ queryKey: ["live-chat", "roster"] });
  }, [agents, client, newOperationKey, queryClient]);
  const onReadingTail = useLiveReadState(continuing, continuation.observedPublication, updateView);
  return (
    <LiveChatViewProvider value={{
      agents, updateView, loading: roster.isPending, failed: roster.isError,
      continuation: selected === null || continuing === undefined ? undefined : {
        ...continuation, address: selected, agent: continuing.agent, generation: continuing.generation,
        label: continuing.alias === null ? liveConversationLabel(continuing) : `Agent ${liveConversationLabel(continuing)}`,
        inspector: continuing,
        onReadingTail,
        unhide: continuing.chat_view?.hidden && continuing.capabilities.set_chat_visibility
          ? () => void updateView(continuing.agent, { action: "set_chat_visibility", hidden: false }).catch((error: unknown) => {
            useStore.getState().showToast(t("visibilityFailed", { error: String(error) }));
          })
          : undefined,
        workspace, attachmentUploads, readAttachment,
        workspaceFile: workspace === undefined || fileScope === undefined ? undefined : files.get(fileScope),
        openWorkspaceFile: workspace === undefined || fileScope === undefined ? undefined : (path, lineRange, sourceItemId) => {
          if (useStore.getState().activeId !== selected) return;
          const anchor = path !== undefined && sourceItemId !== undefined && lineRange === undefined ? fileAnchor(path) : undefined;
          setFiles((current) => {
            const next = new Map(current);
            if (path === undefined) next.delete(fileScope);
            else next.set(fileScope, { path, lineRange, sourceItemId, anchor });
            return next;
          });
        },
        readDocument: (kind, signal) => client.workspaceDocument(continuing, kind, signal),
      },
    }}>
      {children}
    </LiveChatViewProvider>
  );
}

function fileAnchor(path: string): string | undefined {
  const separator = path.indexOf("#");
  if (separator === -1) return undefined;
  try {
    return decodeURIComponent(path.slice(separator + 1)) || undefined;
  } catch {
    return undefined;
  }
}
