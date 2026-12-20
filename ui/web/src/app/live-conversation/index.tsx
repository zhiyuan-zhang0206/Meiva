"use client";

import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useCallback, useEffect, useId, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from "react";

import { liveConversationLabel, type AgentUuid, type ConversationAddress, type LiveChatViewChange, type LiveWorkspaceDocumentKind } from "@/lib/contracts/types";
import { useStore } from "@/lib/state/store";
import { isRetryableLiveRosterError, type LiveChatClient } from "@/lib/transport/host/live";
import type { LiveChatAgent } from "@/lib/transport/host/live-wire";
import type { PendingSendIO } from "@/lib/transport/api";
import { LiveChatViewProvider, type HostCommandCatalog, type LiveContinuationView } from "@/lib/transport/transport-context";

import { useLiveReadState } from "./read-state";
import { useLiveConversation } from "./view";
import { useLiveWorkspaceTabs } from "./workspace-tabs";
import { visibilityFailed } from "@/lib/shared-copy";

const EMPTY_ROSTER: readonly LiveChatAgent[] = [];
// How long an opened Agent the roster does not list may stay "loading" before the view says it is
// unavailable. The roster is asked for it by name (its focus), so a hidden worker is listed; this
// bound only covers an Agent no host answers for.
export const LIVE_FOCUS_WAIT_MS = 15_000;

function rowMatches(row: LiveChatAgent, address: ConversationAddress): boolean {
  return typeof address === "number" ? row.alias === String(address) : row.agent === address;
}

export function LiveChat({ children, client, getJournal }: {
  readonly children: ReactNode;
  readonly client: LiveChatClient;
  readonly getJournal: () => PendingSendIO | null;
}) {
  const [journal] = useState(getJournal);
  const queryClient = useQueryClient();
  const scope = useId();
  const selected = useStore((state) => state.activeId);
  const rosterKey = useMemo(() => ["live-chat", "roster", scope] as const, [scope]);
  const [answeredFocus, setAnsweredFocus] = useState<ConversationAddress | null>(null);
  const [expiredFocus, setExpiredFocus] = useState<ConversationAddress | null>(null);
  const focusedRef = useRef<ConversationAddress | null>(null);
  const roster = useQuery({
    queryKey: rosterKey,
    queryFn: async ({ signal }) => {
      // Only an opened Agent the plain roster did not list is sent as the focus, and stays the focus
      // while it is open: the plain roster remains the common request (and the wire a peer without
      // focus support accepts), and a focused hidden worker does not drop out on the next poll.
      const opened = useStore.getState().activeId;
      const known = queryClient.getQueryData<readonly LiveChatAgent[]>(rosterKey);
      const focus = opened !== null && (focusedRef.current === opened ||
        (known !== undefined && !known.some((row) => rowMatches(row, opened))))
        ? opened
        : null;
      focusedRef.current = focus;
      const rows = await client.roster(signal, focus);
      if (!signal.aborted && focus !== null) setAnsweredFocus(focus);
      return rows;
    },
    gcTime: 0,
    refetchInterval: (query) => {
      const list = query.state.data;
      const found = selected !== null && list?.some((row) => rowMatches(row, selected));
      return selected !== null && list !== undefined && !found && client.hasIncompleteNodes() ? 1_500 : 5_000;
    },
    retry: (_failureCount, error) => isRetryableLiveRosterError(error),
    retryDelay: (attempt) => Math.min(1_000 * 2 ** attempt, 30_000),
  });
  const { failureReason, isError, isFetching, isPending, refetch } = roster;
  const denied = isError && !isRetryableLiveRosterError(roster.error);
  const agents = denied ? EMPTY_ROSTER : roster.data ?? EMPTY_ROSTER;
  const continuing = selected === null ? undefined : agents.find((row) => rowMatches(row, selected));
  const missing = !denied && roster.data !== undefined && selected !== null && continuing === undefined;
  const awaitingFocus = missing && expiredFocus !== selected &&
    (answeredFocus !== selected || client.hasIncompleteNodes());
  const loading = isPending || awaitingFocus;
  useEffect(() => {
    if (!missing) return;
    if (answeredFocus !== selected) {
      void queryClient.invalidateQueries({ queryKey: rosterKey }, { cancelRefetch: false });
    }
    const timeout = window.setTimeout(() => setExpiredFocus(selected), LIVE_FOCUS_WAIT_MS);
    return () => window.clearTimeout(timeout);
  }, [answeredFocus, missing, queryClient, rosterKey, selected]);
  const failed = (isError || failureReason !== null) &&
    (denied || roster.data === undefined || (selected !== null && continuing === undefined));
  const { agent, node, harness, alias, kind } = continuing ?? {};
  const { submit, stop, attachments, workspace_files: workspaceFiles, activity } = continuing?.capabilities ?? {};
  const grant = useMemo<LiveChatAgent | undefined>(() => {
    if (agent === undefined || node === undefined || harness === undefined ||
        alias === undefined || submit === undefined || stop === undefined) return undefined;
    return {
      agent, node, harness, alias,
      ...(kind !== undefined ? { kind } : {}),
      capabilities: { submit, stop, attachments, workspace_files: workspaceFiles, activity },
    };
  }, [activity, agent, alias, attachments, harness, kind, node, stop, submit, workspaceFiles]);
  const fileScope = grant && `${grant.agent}:${grant.node}`;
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
  const readDocument = useMemo(() => grant?.capabilities.workspace_files
    ? (kind: LiveWorkspaceDocumentKind, signal: AbortSignal) => client.workspaceDocument(grant, kind, signal)
    : undefined, [client, grant]);
  const readActivity = useMemo(() => grant?.capabilities.activity
    ? (hours: number | null, signal: AbortSignal) => client.activity(grant, hours, signal)
    : undefined, [client, grant]);
  const attachmentUploads = useMemo(() => grant?.capabilities.attachments && journal !== null ? client.attachmentUploads(grant, journal.subtle) : undefined, [client, grant, journal]);
  const hostCommands = useMemo<HostCommandCatalog | undefined>(() => grant ? {
    key: `${grant.node}:${grant.agent}:${grant.harness}`,
    load: (signal?: AbortSignal) => client.agentCommands(grant, signal),
  } : undefined, [client, grant]);
  const readAttachment = useMemo(() => grant?.capabilities.attachments
    ? (id: string, signal: AbortSignal) => client.readAttachment(grant, id, signal)
    : undefined, [client, grant]);
  const invalidateRoster = useCallback(() => {
    void queryClient.invalidateQueries({ queryKey: rosterKey }, { cancelRefetch: false });
  }, [queryClient, rosterKey]);
  const continuation = useLiveConversation(grant, client, journal, invalidateRoster);
  const updateView = useCallback(async (agent: AgentUuid, change: LiveChatViewChange) => {
    const currentAgents = queryClient.getQueryData<readonly LiveChatAgent[]>(rosterKey) ?? EMPTY_ROSTER;
    const row = currentAgents.find((candidate) => candidate.agent === agent);
    if (!row) throw new Error("The Chat view is unavailable.");
    await client.changeChatView(row, change);
    await queryClient.invalidateQueries({ queryKey: rosterKey, exact: true });
  }, [client, queryClient, rosterKey]);
  const onReadingTail = useLiveReadState(continuing, continuation.observedPublication, updateView);
  const value = useMemo(() => ({
    agents, updateView, loading,
    failure: failed ? { retry: () => { void refetch({ cancelRefetch: false }); }, retrying: isFetching } : undefined,
    continuation: selected === null || continuing === undefined ? undefined : {
      ...continuation, address: selected, agent: continuing.agent,
      label: continuing.alias === null ? liveConversationLabel(continuing) : `Agent ${liveConversationLabel(continuing)}`,
      inspector: continuing,
      onReadingTail,
      unhide: continuing.chat_view?.hidden && continuing.capabilities.set_chat_visibility
        ? () => void updateView(continuing.agent, { action: "set_chat_visibility", hidden: false }).catch((error: unknown) => {
          useStore.getState().showToast(visibilityFailed(String(error)));
        })
        : undefined,
      workspace, attachmentUploads, hostCommands, readAttachment,
      workspaceFile: files.active,
      workspaceTabs: files.tabs,
      closeWorkspaceTab: workspace ? closeWorkspaceTab : undefined,
      openWorkspaceFile: workspace ? openWorkspaceFile : undefined,
      readDocument,
      readActivity,
    },
  }), [
    attachmentUploads, closeWorkspaceTab, hostCommands, continuation, files.active, files.tabs, agents, continuing, onReadingTail,
    openWorkspaceFile, readActivity, readAttachment, readDocument, failed, isFetching, loading, refetch, selected, updateView, workspace,
  ]);
  return (
    <LiveChatViewProvider value={value}>
      {children}
    </LiveChatViewProvider>
  );
}
