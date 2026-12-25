"use client";

import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from "react";

import { liveConversationLabel, withRunState, type AgentUuid, type ConversationAddress, type LiveChatViewChange, type LiveWorkspaceDocumentKind } from "@/lib/contracts/types";
import { useLocalSends } from "@/lib/state/local-sends";
import { useStagedUploads } from "@/lib/state/staged-uploads";
import { useStore } from "@/lib/state/store";
import { isSessionRefusal, type AppliedAt, type ListState, type ListSubscription, type LiveChatClient } from "@/lib/transport/host/live";
import type { LiveChatAgent } from "@/lib/transport/host/live-wire";
import { LiveChatViewProvider, usePage, type HostCommandCatalog, type LiveContinuationView } from "@/lib/transport/transport-context";
import { usePageVisible } from "@/lib/transport/page-visible";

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
  pruneSettledView,
  removePendingChatView,
  setReadingAgent,
  settlePendingChatView,
  type OptimisticChatViewState,
} from "./optimistic-view";
import { useLiveReadState } from "./read-state";
import { useLiveConversation } from "./view";
import { useLiveWorkspaceTabs } from "./workspace-tabs";
import { visibilityFailed } from "@/lib/shared-copy";

const NO_UNAVAILABLE_HOSTS: readonly string[] = [];
const EMPTY_ROSTER: readonly LiveChatAgent[] = [];
const NO_LIST: ListState = { list: null, focus: null, failure: undefined, retrying: false, epoch: 0 };

// Whether the list's rows already include a write, or can no longer be told apart from it: the Host
// left the list, or (`epoch`) a whole new list arrived since the write was sent.
function coveredBy(state: ListState, epoch: number): (at: AppliedAt) => boolean {
  return (at) => state.epoch !== epoch || (state.list !== null &&
    (state.list.unavailableHosts.includes(at.node) || (at.node in state.list.hosts && state.list.hosts[at.node].seq >= at.seq)));
}

interface PendingNest {
  readonly under: AgentUuid | null;
  readonly at?: AppliedAt;
}

interface SeenRow {
  readonly address: ConversationAddress;
  readonly row: LiveChatAgent;
  // Its Host has answered without it.
  readonly gone: boolean;
}

function withoutRunState(row: LiveChatAgent): LiveChatAgent {
  return {
    ...row, status: undefined, working: undefined, active: undefined, liveness: undefined, shells: undefined,
    active_schedules: undefined, active_descendants_count: undefined,
    descendants: undefined,
  };
}

function rowMatches(row: LiveChatAgent, address: ConversationAddress): boolean {
  return typeof address === "number" ? row.alias === String(address) : row.agent === address;
}

export function LiveChat({ children, client, attachmentDigest }: {
  readonly children: ReactNode;
  readonly client: LiveChatClient;
  readonly attachmentDigest?: Pick<SubtleCrypto, "digest">;
}) {
  const { page } = usePage();
  const visible = usePageVisible(page);
  const selected = useStore((state) => state.activeId);
  const mutationIdRef = useRef(0);
  const latestAgentsRef = useRef<readonly LiveChatAgent[]>(EMPTY_ROSTER);
  const clearDispatchedRef = useRef(new Map<AgentUuid, { revision: string; status: "pending" | "failed" }>());
  const [optimistic, setOptimistic] = useState<OptimisticChatViewState>(EMPTY_OPTIMISTIC_CHAT_VIEW);
  const [optimisticLabels, setOptimisticLabels] = useState<OptimisticLabelState>(EMPTY_OPTIMISTIC_LABELS);
  // Nestings sent and not yet in the list. Only the new place is known here: where an Agent
  // returns to when the nesting is taken off is for the Hosts to say.
  const [pendingNests, setPendingNests] = useState<ReadonlyMap<AgentUuid, PendingNest>>(() => new Map());

  // meiva:note
  // The list keeps its rows across a dropped stream, a hidden page and a change of focus, so none of
  // them empties the sidebar or unmounts the open conversation.
  // meiva:link ui/web/src/docs/frontend-state/api-requests.md
  const [listed, setListed] = useState<ListState>(NO_LIST);
  const listedRef = useRef(listed);
  const subscription = useRef<ListSubscription>(null);
  useEffect(() => {
    const held = client.followList({
      state(next) {
        const previous = listedRef.current;
        listedRef.current = next;
        setListed(next);
        const covered = coveredBy(next, previous.epoch);
        setOptimistic((prev) => pruneSettledView(prev, covered));
        setOptimisticLabels((prev) => pruneSettledLabels(prev, covered));
        setPendingNests((prev) => {
          const kept = [...prev].filter(([, nesting]) => !nesting.at || !covered(nesting.at));
          return kept.length === prev.size ? prev : new Map(kept);
        });
        if (isSessionRefusal(next.failure) && next.failure !== previous.failure) {
          useStagedUploads.getState().clear();
          useLocalSends.getState().clear();
        }
      },
    });
    subscription.current = held;
    return () => held.close();
  }, [client]);
  const rawAgents = listed.list?.agents ?? EMPTY_ROSTER;
  // A hidden Agent is in the list only when the stream names it, so the open address is named once
  // the list lacks it, and for as long as it stays open.
  const [focus, setFocus] = useState<ConversationAddress | null>(null);
  const wantedFocus = selected === null ? null
    : focus === selected || (listed.list !== null && !rawAgents.some((row) => rowMatches(row, selected)))
      ? selected : null;
  if (wantedFocus !== focus) setFocus(wantedFocus);
  useEffect(() => {
    subscription.current?.update({ open: visible, focus });
  }, [client, focus, visible]);

  useLayoutEffect(() => {
    latestAgentsRef.current = rawAgents;
  }, [rawAgents]);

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
      projectRosterAgents(rawAgents, optimistic, activeReadingAgent),
      optimisticLabels,
    ),
    [activeReadingAgent, optimistic, optimisticLabels, rawAgents],
  );
  const failed = listed.failure !== undefined;
  const unavailableHosts = failed ? NO_UNAVAILABLE_HOSTS
    : listed.list?.unavailableHosts ?? NO_UNAVAILABLE_HOSTS;
  const listedRow = selected === null ? undefined : agents.find((row) => rowMatches(row, selected));
  // Whether every Host asked has answered a stream that names the open address.
  const answered = !failed && listed.list !== null && listed.focus === selected &&
    listed.list.pendingHosts.length === 0;
  // meiva:note
  // The open conversation stays on the row last seen at its address while that row is not listed.
  // Only its own Host answering without it says that the Agent is gone; its staged attachments then
  // have nowhere to be sent and are dropped. An unreachable Host says nothing.
  const [seen, setSeen] = useState<SeenRow>();
  const held = seen?.address === selected ? seen : undefined;
  let nextSeen = held;
  if (isSessionRefusal(listed.failure)) nextSeen = undefined;
  else if (selected !== null && listedRow !== undefined) {
    if (held?.row !== listedRow || held.gone) nextSeen = { address: selected, row: listedRow, gone: false };
  } else if (held && !held.gone && answered && held.row.node in listed.list.hosts) {
    nextSeen = { ...held, gone: true };
  }
  if (nextSeen !== seen) setSeen(nextSeen);
  const continuing = listedRow ?? (nextSeen?.gone ? undefined : nextSeen?.row);
  // A row that is shown and not listed cannot be read or written; what it was doing is unknown.
  const reachable = listedRow !== undefined;
  const loading = !failed && (listed.list === null || (selected !== null && continuing === undefined && !answered));
  useEffect(() => {
    if (!seen?.gone) return;
    useStagedUploads.getState().release(seen.row.agent);
    useLocalSends.getState().release(seen.row.agent);
  }, [seen]);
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
  // The row loses its open question as soon as the answer is sent. The returned callback keeps it
  // that way from the Host's acceptance on, and brings it back when it did not accept.
  const beginAnswering = useCallback((target: AgentUuid) => {
    const mutationId = ++mutationIdRef.current;
    const epoch = listedRef.current.epoch;
    setOptimistic((prev) => addPendingChatView(prev, {
      id: mutationId, agent: target, change: { action: "answer_questions" },
    }));
    return (applied: AppliedAt | undefined) => {
      setOptimistic((prev) => applied === undefined || coveredBy(listedRef.current, epoch)(applied)
        ? removePendingChatView(prev, mutationId)
        : settlePendingChatView(prev, mutationId, null, applied));
    };
  }, []);
  const continuation = useLiveConversation(grant, client, beginAnswering, reachable);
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
    const epoch = listedRef.current.epoch;
    setOptimistic((prev) => addPendingChatView(prev, { id: mutationId, agent: target, change }));
    try {
      const { view: confirmed, applied } = await client.changeChatView(row, change);
      if (change.action === "clear_chat_unread") {
        const tracked = clearDispatchedRef.current.get(target);
        if (tracked?.revision === change.observed_revision &&
            (confirmed.manual_unread_revision === null ||
              BigInt(confirmed.manual_unread_revision) > BigInt(change.observed_revision))) {
          clearDispatchedRef.current.delete(target);
        }
      }
      setOptimistic((prev) => {
        const covered = coveredBy(listedRef.current, epoch);
        return pruneSettledView(settlePendingChatView(prev, mutationId, confirmed, applied), covered);
      });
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
      throw error;
    }
  }, [client]);
  const setLabel = useCallback(async (target: AgentUuid, label: string) => {
    const row = latestAgentsRef.current.find((candidate) => candidate.agent === target);
    if (!row) throw new Error("The agent is unavailable.");
    const trimmed = label.trim();
    const mutationId = ++mutationIdRef.current;
    const epoch = listedRef.current.epoch;
    setOptimisticLabels((prev) => addPendingLabel(prev, {
      id: mutationId,
      agent: target,
      label: trimmed.length > 0 ? trimmed : null,
    }));
    try {
      const { label: confirmed, applied } = await client.setLabel(row, trimmed);
      setOptimisticLabels((prev) => pruneSettledLabels(
        settlePendingLabel(prev, mutationId, confirmed, applied), coveredBy(listedRef.current, epoch),
      ));
    } catch (error: unknown) {
      setOptimisticLabels((prev) => removePendingLabel(prev, mutationId));
      throw error;
    }
  }, [client]);
  const nest = useCallback(async (target: AgentUuid, nestedUnder: AgentUuid | null) => {
    const row = latestAgentsRef.current.find((candidate) => candidate.agent === target);
    if (!row) throw new Error("The agent is unavailable.");
    const nesting: PendingNest = { under: nestedUnder };
    const epoch = listedRef.current.epoch;
    setPendingNests((prev) => new Map(prev).set(target, nesting));
    // A newer nesting of the same Agent has replaced this one.
    const replace = (next: PendingNest | undefined) => setPendingNests((prev) => {
      if (prev.get(target) !== nesting) return prev;
      const changed = new Map(prev);
      if (next) changed.set(target, next);
      else changed.delete(target);
      return changed;
    });
    try {
      const applied = await client.nest(row, nestedUnder);
      replace(coveredBy(listedRef.current, epoch)(applied) ? undefined : { under: nestedUnder, at: applied });
    } catch (error: unknown) {
      replace(undefined);
      throw error;
    }
  }, [client]);
  const fork = useCallback(async (target: AgentUuid, options: { label: string; prompt?: string }) => {
    const row = latestAgentsRef.current.find((candidate) => candidate.agent === target);
    if (!row) throw new Error("The agent is unavailable.");
    return client.fork(row, options);
  }, [client]);
  const nestedAgents = useMemo(() => (pendingNests.size === 0 ? shownAgents : shownAgents.map((row) => {
    const under = pendingNests.get(row.agent)?.under;
    if (under === undefined) return row;
    return under === null
      ? { ...row, nested_under: undefined }
      : { ...row, nested_under: under, parent: { agent: under } };
  })), [pendingNests, shownAgents]);
  const onReadingTail = useLiveReadState(
    listedRow,
    continuation.observedTailSeq,
    updateView,
    undefined,
    isManualClearAttempted,
  );
  const releases = useMemo(() => Object.fromEntries(
    Object.entries(listed.list?.hosts ?? {}).map(([name, host]) => [name, host.release]),
  ), [listed.list]);
  const value = useMemo(() => ({
    releases, agents: nestedAgents, updateView, setLabel, nest, fork, beginReading, loading, unavailableHosts,
    failure: failed ? { retry: () => client.retryList(), retrying: listed.retrying } : undefined,
    continuation: selected === null || continuing === undefined ? undefined : {
      ...continuation, address: selected, agent: continuing.agent,
      label: continuing.alias === null ? liveConversationLabel(continuing) : `Agent ${liveConversationLabel(continuing)}`,
      inspector: nestedAgents.find((row) => row.agent === continuing.agent) ?? withoutRunState(continuing),
      onReadingTail,
      unhide: reachable && continuing.chat_view?.hidden
        ? () => void updateView(continuing.agent, { action: "set_chat_visibility", hidden: false }).catch((error: unknown) => {
          useStore.getState().showToast(visibilityFailed(String(error)));
        })
        : undefined,
      workspace, attachmentUploads, hostCommands, readAttachment,
      workspaceFile: files.active,
      workspaceTabs: files.tabs,
      closeWorkspaceTab: workspace ? closeWorkspaceTab : undefined,
      openWorkspaceFile: workspace ? openWorkspaceFile : undefined,
      // Not asked while unreachable, so the panel keeps what it last read.
      readDocument: reachable ? readDocument : undefined,
      readActivity,
    },
  }), [
    attachmentUploads, beginReading, closeWorkspaceTab, fork, hostCommands, continuation, files.active, files.tabs, nest, nestedAgents, continuing, onReadingTail,
    openWorkspaceFile, reachable, readActivity, readAttachment, readDocument, failed, listed.retrying, loading, client, releases, selected, setLabel, unavailableHosts, updateView, workspace,
  ]);
  return (
    <LiveChatViewProvider value={value}>
      {children}
    </LiveChatViewProvider>
  );
}
