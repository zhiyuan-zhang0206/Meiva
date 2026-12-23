"use client";

import { keepPreviousData, useQuery, useQueryClient } from "@tanstack/react-query";
import { useCallback, useEffect, useId, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from "react";

import { liveConversationLabel, withRunState, type AgentUuid, type ConversationAddress, type LiveChatViewChange, type LiveWorkspaceDocumentKind } from "@/lib/contracts/types";
import { useLocalSends } from "@/lib/state/local-sends";
import { useStagedUploads } from "@/lib/state/staged-uploads";
import { useStore } from "@/lib/state/store";
import { isSessionRefusal, type LiveChatClient } from "@/lib/transport/host/live";
import type { LiveChatAgent, LiveRosterSnapshot } from "@/lib/transport/host/live-wire";
import { LiveChatViewProvider, type HostCommandCatalog, type LiveContinuationView } from "@/lib/transport/transport-context";

import {
  addPendingLabel,
  EMPTY_OPTIMISTIC_LABELS,
  projectRosterLabels,
  pruneSettledLabels,
  removePendingLabel,
  settlePendingLabel,
  type OptimisticLabelState,
} from "./optimistic-label";
import {
  addPendingChatView,
  EMPTY_OPTIMISTIC_CHAT_VIEW,
  projectRosterAgents,
  pruneSettledRoster,
  removePendingChatView,
  setReadingAgent,
  settlePendingChatView,
  type OptimisticChatViewState,
} from "./optimistic-view";
import { useLiveReadState } from "./read-state";
import { useLiveConversation } from "./view";
import { useLiveWorkspaceTabs } from "./workspace-tabs";
import { visibilityFailed } from "@/lib/shared-copy";

interface RosterRead {
  readonly snapshot: LiveRosterSnapshot;
  readonly startedAtSeq: number;
}

const NO_UNAVAILABLE_HOSTS: readonly string[] = [];
const EMPTY_ROSTER: readonly LiveChatAgent[] = [];

function rowMatches(row: LiveChatAgent, address: ConversationAddress): boolean {
  return typeof address === "number" ? row.alias === String(address) : row.agent === address;
}

export function LiveChat({ children, client, attachmentDigest }: {
  readonly children: ReactNode;
  readonly client: LiveChatClient;
  readonly attachmentDigest?: Pick<SubtleCrypto, "digest">;
}) {
  const queryClient = useQueryClient();
  const scope = useId();
  const selected = useStore((state) => state.activeId);
  const rosterPrefixKey = useMemo(() => ["live-chat", "roster", scope] as const, [scope]);
  const rosterKey = useMemo(() => ["live-chat", "roster", scope, selected] as const, [scope, selected]);
  const rosterKeyRef = useRef<readonly unknown[]>(rosterKey);
  const mutationIdRef = useRef(0);
  const settledSeqRef = useRef(0);
  const latestAgentsRef = useRef<readonly LiveChatAgent[]>(EMPTY_ROSTER);
  const clearDispatchedRef = useRef(new Map<AgentUuid, { revision: string; status: "pending" | "failed" }>());
  const [optimistic, setOptimistic] = useState<OptimisticChatViewState>(EMPTY_OPTIMISTIC_CHAT_VIEW);
  const [optimisticLabels, setOptimisticLabels] = useState<OptimisticLabelState>(EMPTY_OPTIMISTIC_LABELS);
  // meiva:note
  // The last successful read, held across failed polls and across a change of query key, so a
  // poll that fails never empties the sidebar or unmounts the open conversation.
  // meiva:link ui/web/src/docs/frontend-state/api-requests.md
  const [known, setKnown] = useState<RosterRead>();

  const roster = useQuery({
    queryKey: rosterKey,
    queryFn: async ({ signal }): Promise<RosterRead> => {
      const startedAtSeq = settledSeqRef.current;
      const snapshot = await client.roster(signal, selected).catch((error: unknown) => {
        if (!signal.aborted && isSessionRefusal(error)) {
          setKnown(undefined);
          useStagedUploads.getState().clear();
          useLocalSends.getState().clear();
        }
        throw error;
      });
      signal.throwIfAborted();
      setOptimistic((prev) => pruneSettledRoster(prev, snapshot.agents, startedAtSeq));
      setOptimisticLabels((prev) => pruneSettledLabels(prev, snapshot.agents, startedAtSeq));
      const read = { snapshot, startedAtSeq };
      setKnown(read);
      return read;
    },
    placeholderData: keepPreviousData,
    structuralSharing: false,
    gcTime: 0,
    staleTime: 0,
    refetchOnWindowFocus: true,
    refetchInterval: 5_000,
    retry: false,
  });
  const { isError, isFetching, isPending, isPlaceholderData, refetch } = roster;
  const rawAgents = known?.snapshot.agents ?? EMPTY_ROSTER;
  const pollStartedAtSeq = known?.startedAtSeq;

  useLayoutEffect(() => {
    rosterKeyRef.current = rosterKey;
    latestAgentsRef.current = rawAgents;
  }, [rawAgents, rosterKey]);

  useEffect(() => {
    for (const row of rawAgents) {
      const tracked = clearDispatchedRef.current.get(row.agent);
      if (!tracked || !row.chat_view) continue;
      if (
        row.chat_view.manual_unread_revision === null ||
        BigInt(row.chat_view.manual_unread_revision) > BigInt(tracked.revision)
      ) {
        clearDispatchedRef.current.delete(row.agent);
      }
    }
  }, [rawAgents]);

  useEffect(() => {
    for (const [agentId, tracked] of clearDispatchedRef.current) {
      if (tracked.status !== "failed") continue;
      const row = latestAgentsRef.current.find((candidate) => candidate.agent === agentId);
      if (!row || selected === null || !rowMatches(row, selected)) {
        clearDispatchedRef.current.delete(agentId);
      }
    }
  }, [selected]);

  const activeReadingAgent = useMemo(() => {
    if (selected === null || optimistic.readingAgent === null) return null;
    const row = rawAgents.find((candidate) => candidate.agent === optimistic.readingAgent);
    return row && rowMatches(row, selected) ? optimistic.readingAgent : null;
  }, [optimistic.readingAgent, rawAgents, selected]);

  const agents = useMemo(
    () => projectRosterLabels(
      projectRosterAgents(rawAgents, optimistic, activeReadingAgent, pollStartedAtSeq),
      optimisticLabels,
      pollStartedAtSeq,
    ),
    [activeReadingAgent, optimistic, optimisticLabels, pollStartedAtSeq, rawAgents],
  );
  const unavailableHosts = isError || isPlaceholderData
    ? NO_UNAVAILABLE_HOSTS : known?.snapshot.unavailableHosts ?? NO_UNAVAILABLE_HOSTS;
  const continuing = selected === null ? undefined : agents.find((row) => rowMatches(row, selected));
  const loading = isPending || (isPlaceholderData && selected !== null && continuing === undefined);
  const failed = isError;
  // meiva:note
  // Only a successful read focused on the open address can say its Agent is gone; its staged
  // attachments then have nowhere to be sent and are dropped.
  const shownRef = useRef<{ readonly address: ConversationAddress; readonly agent: AgentUuid }>(undefined);
  const answered = !isError && !isPending && !isPlaceholderData;
  useEffect(() => {
    if (selected === null) return;
    if (continuing !== undefined) {
      shownRef.current = { address: selected, agent: continuing.agent };
    } else if (answered && shownRef.current?.address === selected) {
      useStagedUploads.getState().release(shownRef.current.agent);
      useLocalSends.getState().release(shownRef.current.agent);
    }
  }, [answered, continuing, selected]);
  const { agent, node, harness, alias, kind } = continuing ?? {};
  const { stop, attachments, workspace_files: workspaceFiles } = continuing?.capabilities ?? {};
  const grant = useMemo<LiveChatAgent | undefined>(() => {
    if (agent === undefined || node === undefined || harness === undefined ||
        alias === undefined || stop === undefined) return undefined;
    return {
      agent, node, harness, alias,
      ...(kind !== undefined ? { kind } : {}),
      capabilities: { stop, attachments, workspace_files: workspaceFiles },
    };
  }, [agent, alias, attachments, harness, kind, node, stop, workspaceFiles]);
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
  const readActivity = useMemo(() => grant
    ? (hours: number | null, signal: AbortSignal) => client.activity(grant, hours, signal)
    : undefined, [client, grant]);
  const attachmentUploads = useMemo(() => grant?.capabilities.attachments && attachmentDigest
    ? client.attachmentUploads(grant, attachmentDigest)
    : undefined, [attachmentDigest, client, grant]);
  const hostCommands = useMemo<HostCommandCatalog | undefined>(() => grant ? {
    key: `${grant.node}:${grant.agent}:${grant.harness}`,
    load: (signal?: AbortSignal) => client.agentCommands(grant, signal),
  } : undefined, [client, grant]);
  const readAttachment = useMemo(() => grant?.capabilities.attachments
    ? (id: string, signal: AbortSignal) => client.readAttachment(grant, id, signal)
    : undefined, [client, grant]);
  const invalidateRoster = useCallback(() => {
    void queryClient.invalidateQueries({ queryKey: rosterKeyRef.current, exact: true }, { cancelRefetch: false });
  }, [queryClient]);
  const refreshRoster = useCallback(async () => {
    await queryClient.invalidateQueries({ queryKey: rosterPrefixKey }, { cancelRefetch: false });
  }, [queryClient, rosterPrefixKey]);
  // The row loses its open question as soon as the answer is sent. The returned callback keeps it
  // that way once the Host accepted the answer, and brings it back when it did not.
  const beginAnswering = useCallback((target: AgentUuid) => {
    const mutationId = ++mutationIdRef.current;
    setOptimistic((prev) => addPendingChatView(prev, {
      id: mutationId, agent: target, change: { action: "answer_questions" },
    }));
    void queryClient.cancelQueries({ queryKey: rosterPrefixKey });
    return (accepted: boolean) => {
      if (accepted) {
        const settledAtSeq = ++settledSeqRef.current;
        setOptimistic((prev) => settlePendingChatView(prev, mutationId, null, settledAtSeq));
      } else {
        setOptimistic((prev) => removePendingChatView(prev, mutationId));
      }
      void queryClient.invalidateQueries({ queryKey: rosterKeyRef.current, exact: true });
    };
  }, [queryClient, rosterPrefixKey]);
  const continuation = useLiveConversation(grant, client, invalidateRoster, beginAnswering);
  const { run } = continuation;
  // The sidebar and the inspector show the open agent's run state from its conversation, so they
  // change together with it and an older roster read cannot contradict it.
  const shownAgents = useMemo(
    () => (run === undefined ? agents : agents.map((row) => (row.agent === agent ? withRunState(row, run) : row))),
    [agent, agents, run],
  );
  const beginReading = useCallback((target: AgentUuid | null) => {
    setOptimistic((prev) => setReadingAgent(prev, target));
  }, []);
  const isManualClearAttempted = useCallback((target: AgentUuid, revision: string) => {
    return clearDispatchedRef.current.get(target)?.revision === revision;
  }, []);
  const updateView = useCallback(async (target: AgentUuid, change: LiveChatViewChange) => {
    const row = latestAgentsRef.current.find((candidate) => candidate.agent === target);
    if (!row) throw new Error("The Chat view is unavailable.");
    const mutationId = ++mutationIdRef.current;
    if (change.action === "clear_chat_unread") {
      clearDispatchedRef.current.set(target, { revision: change.observed_revision, status: "pending" });
    }
    setOptimistic((prev) => addPendingChatView(prev, { id: mutationId, agent: target, change }));
    void queryClient.cancelQueries({ queryKey: rosterPrefixKey });
    try {
      const confirmed = await client.changeChatView(row, change);
      const settledAtSeq = ++settledSeqRef.current;
      if (change.action === "clear_chat_unread") {
        const tracked = clearDispatchedRef.current.get(target);
        if (tracked?.revision === change.observed_revision &&
            (confirmed.manual_unread_revision === null ||
              BigInt(confirmed.manual_unread_revision) > BigInt(change.observed_revision))) {
          clearDispatchedRef.current.delete(target);
        }
      }
      setOptimistic((prev) => settlePendingChatView(prev, mutationId, confirmed, settledAtSeq));
      await queryClient.invalidateQueries({ queryKey: rosterKeyRef.current, exact: true });
    } catch (error: unknown) {
      if (change.action === "clear_chat_unread") {
        const tracked = clearDispatchedRef.current.get(target);
        if (tracked?.revision === change.observed_revision) {
          clearDispatchedRef.current.set(target, { revision: change.observed_revision, status: "failed" });
        }
      }
      setOptimistic((prev) => removePendingChatView(
        prev,
        mutationId,
        change.action === "advance_chat_seen" ? target : undefined,
      ));
      if (queryClient.getQueryData(rosterKeyRef.current) === undefined) {
        void queryClient.invalidateQueries({ queryKey: rosterKeyRef.current, exact: true }, { cancelRefetch: false });
      }
      throw error;
    }
  }, [client, queryClient, rosterPrefixKey]);
  const setLabel = useCallback(async (target: AgentUuid, label: string) => {
    const row = latestAgentsRef.current.find((candidate) => candidate.agent === target);
    if (!row) throw new Error("The agent is unavailable.");
    const trimmed = label.trim();
    const mutationId = ++mutationIdRef.current;
    setOptimisticLabels((prev) => addPendingLabel(prev, {
      id: mutationId,
      agent: target,
      label: trimmed.length > 0 ? trimmed : null,
    }));
    void queryClient.cancelQueries({ queryKey: rosterPrefixKey });
    try {
      const confirmed = await client.setLabel(row, trimmed);
      const settledAtSeq = ++settledSeqRef.current;
      setOptimisticLabels((prev) => settlePendingLabel(prev, mutationId, confirmed, settledAtSeq));
      await queryClient.invalidateQueries({ queryKey: rosterKeyRef.current, exact: true });
    } catch (error: unknown) {
      setOptimisticLabels((prev) => removePendingLabel(prev, mutationId));
      if (queryClient.getQueryData(rosterKeyRef.current) === undefined) {
        void queryClient.invalidateQueries({ queryKey: rosterKeyRef.current, exact: true }, { cancelRefetch: false });
      }
      throw error;
    }
  }, [client, queryClient, rosterPrefixKey]);
  // Nestings sent and not yet in the roster. Only the new place is known here: where an Agent
  // returns to when the nesting is taken off is for the Hosts to say.
  const [pendingNests, setPendingNests] = useState<ReadonlyMap<AgentUuid, AgentUuid | null>>(() => new Map());
  const nest = useCallback(async (target: AgentUuid, nestedUnder: AgentUuid | null) => {
    const row = latestAgentsRef.current.find((candidate) => candidate.agent === target);
    if (!row) throw new Error("The agent is unavailable.");
    setPendingNests((prev) => new Map(prev).set(target, nestedUnder));
    void queryClient.cancelQueries({ queryKey: rosterPrefixKey });
    try {
      await client.nest(row, nestedUnder);
      await queryClient.invalidateQueries({ queryKey: rosterKeyRef.current, exact: true });
    } finally {
      setPendingNests((prev) => {
        const next = new Map(prev);
        next.delete(target);
        return next;
      });
    }
  }, [client, queryClient, rosterPrefixKey]);
  const nestedAgents = useMemo(() => (pendingNests.size === 0 ? shownAgents : shownAgents.map((row) => {
    const under = pendingNests.get(row.agent);
    if (under === undefined) return row;
    return under === null
      ? { ...row, nested_under: undefined }
      : { ...row, nested_under: under, parent: { agent: under } };
  })), [pendingNests, shownAgents]);
  const onReadingTail = useLiveReadState(
    continuing,
    continuation.observedTailSeq,
    updateView,
    undefined,
    isManualClearAttempted,
  );
  const value = useMemo(() => ({
    agents: nestedAgents, updateView, setLabel, nest, beginReading, refreshRoster, loading, unavailableHosts,
    failure: failed ? { retry: () => { void refetch({ cancelRefetch: false }); }, retrying: isFetching } : undefined,
    continuation: selected === null || continuing === undefined ? undefined : {
      ...continuation, address: selected, agent: continuing.agent,
      label: continuing.alias === null ? liveConversationLabel(continuing) : `Agent ${liveConversationLabel(continuing)}`,
      inspector: nestedAgents.find((row) => row.agent === continuing.agent),
      onReadingTail,
      unhide: continuing.chat_view?.hidden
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
    attachmentUploads, beginReading, closeWorkspaceTab, hostCommands, continuation, files.active, files.tabs, nest, nestedAgents, continuing, onReadingTail,
    openWorkspaceFile, readActivity, readAttachment, readDocument, failed, isFetching, loading, refetch, refreshRoster, selected, setLabel, unavailableHosts, updateView, workspace,
  ]);
  return (
    <LiveChatViewProvider value={value}>
      {children}
    </LiveChatViewProvider>
  );
}
