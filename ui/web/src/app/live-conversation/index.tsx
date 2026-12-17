"use client";

import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useTranslations } from "next-intl";
import { useCallback, useEffect, useId, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from "react";

import { isExternalAgent, liveConversationLabel, type AgentUuid, type ConversationAddress, type LiveChatViewChange, type LiveChatViewState, type LiveWorkspaceDocumentKind } from "@/lib/contracts/types";
import { useStore } from "@/lib/state/store";
import { isRetryableLiveRosterError, type LiveChatClient } from "@/lib/transport/frozen-chat/live";
import type { LiveChatAgent } from "@/lib/transport/frozen-chat/live-wire";
import type { PendingSendIO } from "@/lib/transport/api";
import { newOperationKey } from "@/lib/transport/operation-key";
import { LiveChatViewProvider, type HostCommandCatalog, type LiveContinuationView } from "@/lib/transport/transport-context";

import {
  chatViewScope,
  chatViewsEqual,
  pruneSettledOverrides,
  resolveOptimisticChatView,
  type PendingChatViewOp,
  type SettledChatViewOverride,
} from "./optimistic-view";
import { useLiveReadState } from "./read-state";
import { useLiveConversation } from "./view";
import { useLiveWorkspaceTabs } from "./workspace-tabs";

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
  const t = useTranslations("agentRow");
  const viewAttempts = useRef(new Map<string, { fingerprint: string; key: string }>());
  const [pendingViewOps, setPendingViewOps] = useState<readonly PendingChatViewOp[]>([]);
  const [settledViewOverrides, setSettledViewOverrides] = useState<ReadonlyMap<string, SettledChatViewOverride>>(
    () => new Map(),
  );
  const nextViewOpId = useRef(1);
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
      try {
        const rows = await client.roster(signal, focus);
        if (!signal.aborted) {
          if (focus !== null) setAnsweredFocus(focus);
          setSettledViewOverrides((current) =>
            current.size === 0 ? current : pruneSettledOverrides(current, rows));
        }
        return rows;
      } catch (error: unknown) {
        if (!signal.aborted && !isRetryableLiveRosterError(error)) {
          queryClient.setQueryData<readonly LiveChatAgent[]>(rosterKey, (previous) =>
            previous === undefined ? undefined : EMPTY_ROSTER);
          setSettledViewOverrides((current) => (current.size === 0 ? current : new Map()));
        }
        throw error;
      }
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
  const agents = roster.data ?? EMPTY_ROSTER;
  const continuing = selected === null ? undefined : agents.find((row) => rowMatches(row, selected));
  const missing = roster.data !== undefined && selected !== null && continuing === undefined;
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
    (roster.data === undefined || (selected !== null && continuing === undefined));
  const { agent, node, generation, harness, alias, kind } = continuing ?? {};
  const { submit, stop, attachments, workspace_files: workspaceFiles, activity } = continuing?.capabilities ?? {};
  const grant = useMemo<LiveChatAgent | undefined>(() => {
    if (agent === undefined || node === undefined || generation === undefined || harness === undefined ||
        alias === undefined || submit === undefined || stop === undefined) return undefined;
    return {
      agent, node, generation, harness, alias,
      ...(kind !== undefined ? { kind } : {}),
      capabilities: { submit, stop, attachments, workspace_files: workspaceFiles, activity },
    };
  }, [activity, agent, alias, attachments, generation, harness, kind, node, stop, submit, workspaceFiles]);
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
  const readDocument = useMemo(() => grant?.capabilities.workspace_files
    ? (kind: LiveWorkspaceDocumentKind, signal: AbortSignal) => client.workspaceDocument(grant, kind, signal)
    : undefined, [client, grant]);
  const readActivity = useMemo(() => grant?.capabilities.activity
    ? (hours: number | null, signal: AbortSignal) => client.activity(grant, hours, signal)
    : undefined, [client, grant]);
  const attachmentUploads = useMemo(() => grant?.capabilities.attachments && journal !== null ? client.attachmentUploads(grant, journal.subtle) : undefined, [client, grant, journal]);
  const hostCommands = useMemo<HostCommandCatalog | undefined>(() => grant ? {
    key: `${grant.node}:${grant.agent}:${grant.generation}:${grant.harness}`,
    load: (signal?: AbortSignal) => client.agentCommands(grant, signal),
  } : undefined, [client, grant]);
  const readAttachment = useMemo(() => grant?.capabilities.attachments
    ? (id: string, signal: AbortSignal) => client.readAttachment(grant, id, signal)
    : undefined, [client, grant]);
  const invalidateRoster = useCallback(() => {
    void queryClient.invalidateQueries({ queryKey: rosterKey }, { cancelRefetch: false });
  }, [queryClient, rosterKey]);
  const continuation = useLiveConversation(grant, client, journal);
  const updateView = useCallback(async (agent: AgentUuid, change: LiveChatViewChange) => {
    const currentAgents = queryClient.getQueryData<readonly LiveChatAgent[]>(rosterKey) ?? EMPTY_ROSTER;
    const row = currentAgents.find((candidate) => candidate.agent === agent);
    if (!row) throw new Error("The Chat view is unavailable.");
    const viewScope = chatViewScope(row);
    const baseline = row.chat_view;
    const target = `${viewScope}:${change.action}`;
    const fingerprint = JSON.stringify(change);
    const pending = viewAttempts.current.get(target);
    const current = pending?.fingerprint === fingerprint ? pending : { fingerprint, key: newOperationKey() };
    viewAttempts.current.set(target, current);
    const opId = nextViewOpId.current++;
    setPendingViewOps((prev) => [...prev, { id: opId, scope: viewScope, change }]);
    try {
      const confirmed = await client.changeChatView(row, change, current.key);
      if (viewAttempts.current.get(target) === current) viewAttempts.current.delete(target);
      void queryClient.cancelQueries({ queryKey: rosterKey });
      queryClient.setQueryData<readonly LiveChatAgent[]>(rosterKey, (previous) =>
        previous?.map((candidate) =>
          chatViewScope(candidate) === viewScope ? { ...candidate, chat_view: confirmed } : candidate));
      setPendingViewOps((prev) => prev.filter((op) => op.id !== opId));
      if (baseline && !chatViewsEqual(baseline, confirmed)) {
        setSettledViewOverrides((prev) => {
          const next = new Map(prev);
          next.set(viewScope, { baseline, confirmed, remainingPolls: 2 });
          return next;
        });
      }
      invalidateRoster();
    } catch (error: unknown) {
      setPendingViewOps((prev) => prev.filter((op) => op.id !== opId));
      throw error;
    }
  }, [client, invalidateRoster, queryClient, rosterKey]);
  const onReadingTail = useLiveReadState(continuing, continuation.observedPublication, updateView);
  const liveAgents = useMemo<readonly LiveChatAgent[]>(() => {
    let statusTarget: { readonly agent: AgentUuid; readonly status: LiveChatAgent["status"] } | undefined;
    if (continuing !== undefined && !continuation.loading && continuation.available) {
      const liveStatus = continuation.hasActiveWork
        ? "running"
        : isExternalAgent(continuing)
          ? continuing.status
          : "idling";
      if (continuing.status !== liveStatus) {
        statusTarget = { agent: continuing.agent, status: liveStatus };
      }
    }
    if (statusTarget === undefined && pendingViewOps.length === 0 && settledViewOverrides.size === 0) {
      return agents;
    }
    const mapped = agents.map((row) => {
      const nextStatus = statusTarget?.agent === row.agent ? statusTarget.status : row.status;
      const viewScope = chatViewScope(row);
      const settled = settledViewOverrides.get(viewScope);
      const pendingChanges = pendingViewOps
        .filter((op) => op.scope === viewScope)
        .map((op) => op.change);
      let nextView: LiveChatViewState | undefined;
      if (row.chat_view != null && (settled !== undefined || pendingChanges.length > 0)) {
        const candidate = resolveOptimisticChatView(row.chat_view, settled, pendingChanges);
        if (!chatViewsEqual(row.chat_view, candidate)) nextView = candidate;
      }
      const statusChanged = nextStatus !== row.status;
      if (!statusChanged && nextView === undefined) return row;
      return {
        ...row,
        ...(statusChanged ? { status: nextStatus } : {}),
        ...(nextView !== undefined ? { chat_view: nextView } : {}),
      };
    });
    return mapped.some((row, index) => row !== agents[index]) ? mapped : agents;
  }, [
    agents,
    continuing,
    continuation.available,
    continuation.hasActiveWork,
    continuation.loading,
    pendingViewOps,
    settledViewOverrides,
  ]);
  const liveContinuing = continuing === undefined ? undefined : (liveAgents.find((row) => row.agent === continuing.agent) ?? continuing);
  const value = useMemo(() => ({
    agents: liveAgents, updateView, loading,
    failure: failed ? { retry: () => { void refetch({ cancelRefetch: false }); }, retrying: isFetching } : undefined,
    continuation: selected === null || liveContinuing === undefined ? undefined : {
      ...continuation, address: selected, agent: liveContinuing.agent, generation: liveContinuing.generation,
      label: liveContinuing.alias === null ? liveConversationLabel(liveContinuing) : `Agent ${liveConversationLabel(liveContinuing)}`,
      inspector: liveContinuing,
      onReadingTail,
      unhide: liveContinuing.chat_view?.hidden && liveContinuing.capabilities.set_chat_visibility
        ? () => void updateView(liveContinuing.agent, { action: "set_chat_visibility", hidden: false }).catch((error: unknown) => {
          useStore.getState().showToast(t("visibilityFailed", { error: String(error) }));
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
    attachmentUploads, closeWorkspaceTab, hostCommands, continuation, files.active, files.tabs, liveAgents, liveContinuing, onReadingTail,
    openWorkspaceFile, readActivity, readAttachment, readDocument, failed, isFetching, loading, refetch, selected, t, updateView, workspace,
  ]);
  return (
    <LiveChatViewProvider value={value}>
      {children}
    </LiveChatViewProvider>
  );
}
