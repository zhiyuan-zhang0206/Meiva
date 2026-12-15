"use client";

import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useTranslations } from "next-intl";
import { useCallback, useId, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from "react";

import { liveConversationLabel, type AgentUuid, type LiveChatViewChange, type LiveWorkspaceDocumentKind } from "@/lib/contracts/types";
import { useStore } from "@/lib/state/store";
import { isRetryableLiveRosterError, type LiveChatClient } from "@/lib/transport/frozen-chat/live";
import type { LiveChatAgent } from "@/lib/transport/frozen-chat/live-wire";
import type { PendingSendIO } from "@/lib/transport/api";
import { LiveChatViewProvider, useApi, type LiveContinuationView } from "@/lib/transport/transport-context";

import { useLiveReadState } from "./read-state";
import { useLiveConversation } from "./view";
import { useLiveWorkspaceTabs } from "./workspace-tabs";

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
  const scope = useId();
  const selected = useStore((state) => state.activeId);
  const rosterKey = useMemo(() => ["live-chat", "roster", scope] as const, [scope]);
  const roster = useQuery({
    queryKey: rosterKey,
    queryFn: async ({ signal }) => {
      try {
        return await client.roster(signal);
      } catch (error: unknown) {
        if (!signal.aborted && !isRetryableLiveRosterError(error)) {
          queryClient.setQueryData<readonly LiveChatAgent[]>(rosterKey, (previous) =>
            previous === undefined ? undefined : EMPTY_ROSTER);
        }
        throw error;
      }
    },
    gcTime: 0,
    refetchInterval: (query) => {
      const list = query.state.data;
      const found = list?.some((row) =>
        typeof selected === "number" ? row.alias === String(selected) : row.agent === selected);
      return selected !== null && list !== undefined && !found && client.hasIncompleteNodes() ? 1_500 : 5_000;
    },
    retry: (_failureCount, error) => isRetryableLiveRosterError(error),
    retryDelay: (attempt) => Math.min(1_000 * 2 ** attempt, 30_000),
  });
  const { failureReason, isError, isFetching, isPending, refetch } = roster;
  const agents = roster.data ?? EMPTY_ROSTER;
  const continuing = agents.find((row) =>
    typeof selected === "number" ? row.alias === String(selected) : row.agent === selected);
  const awaitingIncomplete = roster.data !== undefined && selected !== null &&
    continuing === undefined && client.hasIncompleteNodes();
  const loading = isPending || awaitingIncomplete;
  const failed = (isError || failureReason !== null) &&
    (roster.data === undefined || (selected !== null && continuing === undefined));
  const { agent, node, generation, harness, alias } = continuing ?? {};
  const { submit, stop, attachments, workspace_files: workspaceFiles } = continuing?.capabilities ?? {};
  const grant = useMemo<LiveChatAgent | undefined>(() => {
    if (agent === undefined || node === undefined || generation === undefined || harness === undefined ||
        alias === undefined || submit === undefined || stop === undefined) return undefined;
    return { agent, node, generation, harness, alias, capabilities: { submit, stop, attachments, workspace_files: workspaceFiles } };
  }, [agent, alias, attachments, generation, harness, node, stop, submit, workspaceFiles]);
  const fileScope = grant && `${grant.agent}:${grant.node}:${grant.generation}`;
  const workspace = useMemo(() => grant?.capabilities.workspace_files ? client.workspace(grant) : undefined, [client, grant]);
  const files = useLiveWorkspaceTabs(workspace ? fileScope : undefined);
  const fileActions = useRef({ workspace, open: files.open, close: files.close });
  useLayoutEffect(() => {
    fileActions.current = { workspace, open: files.open, close: files.close };
  }, [files.open, files.close, workspace]);
  const openWorkspaceFile = useCallback<NonNullable<LiveContinuationView["openWorkspaceFile"]>>((...args) => {
    if (fileActions.current.workspace === workspace && useStore.getState().activeId === selected) {
      fileActions.current.open(...args);
    }
  }, [selected, workspace]);
  const closeWorkspaceTab = useCallback<NonNullable<LiveContinuationView["closeWorkspaceTab"]>>((...args) => {
    if (fileActions.current.workspace === workspace) fileActions.current.close(...args);
  }, [workspace]);
  const readDocument = useMemo(() => grant
    ? (kind: LiveWorkspaceDocumentKind, signal: AbortSignal) => client.workspaceDocument(grant, kind, signal)
    : undefined, [client, grant]);
  const readActivity = useMemo(() => grant
    ? (hours: number | null, signal: AbortSignal) => client.activity(grant, hours, signal)
    : undefined, [client, grant]);
  const attachmentUploads = useMemo(() => grant?.capabilities.attachments && journal !== null ? client.attachmentUploads(grant, journal.subtle) : undefined, [client, grant, journal]);
  const readAttachment = useMemo(() => grant?.capabilities.attachments
    ? (id: string, signal: AbortSignal) => client.readAttachment(grant, id, signal)
    : undefined, [client, grant]);
  const continuation = useLiveConversation(grant, client, journal);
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
    void queryClient.invalidateQueries({ queryKey: rosterKey }, { cancelRefetch: false });
  }, [agents, client, newOperationKey, queryClient, rosterKey]);
  const onReadingTail = useLiveReadState(continuing, continuation.observedPublication, updateView);
  const liveAgents = useMemo<readonly LiveChatAgent[]>(() => {
    if (continuing === undefined || continuation.loading || !continuation.available) return agents;
    const liveStatus: "running" | "idling" = continuation.hasActiveWork ? "running" : "idling";
    if (continuing.status === liveStatus) return agents;
    return agents.map((row) => row.agent === continuing.agent ? { ...row, status: liveStatus } : row);
  }, [agents, continuing, continuation.available, continuation.hasActiveWork, continuation.loading]);
  const value = useMemo(() => ({
    agents: liveAgents, updateView, loading,
    failure: failed ? { retry: () => { void refetch({ cancelRefetch: false }); }, retrying: isFetching } : undefined,
    continuation: selected === null || continuing === undefined || readDocument === undefined ? undefined : {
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
      workspaceFile: files.active,
      workspaceTabs: files.tabs,
      closeWorkspaceTab: workspace ? closeWorkspaceTab : undefined,
      openWorkspaceFile: workspace ? openWorkspaceFile : undefined,
      readDocument,
      readActivity,
    },
  }), [
    attachmentUploads, closeWorkspaceTab, continuation, continuing, files.active, files.tabs, liveAgents, onReadingTail,
    openWorkspaceFile, readActivity, readAttachment, readDocument, failed, isFetching, loading, refetch, selected, t, updateView, workspace,
  ]);
  return (
    <LiveChatViewProvider value={value}>
      {children}
    </LiveChatViewProvider>
  );
}
