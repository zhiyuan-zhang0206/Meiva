"use client";

import {
  createContext,
  createElement,
  useCallback,
  useContext,
  useEffect,
  useState,
  useSyncExternalStore,
  type ReactNode,
} from "react";
import { errMsg } from "../contracts/errors";
import type { ConnectionEvent, SystemEvent, TimelineSignal } from "../contracts/types";
import { useDocumentVisible } from "../layout/use-document-visible";
import { useApi, useWallNow } from "../transport/transport-context";
import { useAgentEventStream, useTimelineSignals } from "../transport/useEventStream";
import {
  RuntimeTimelinePool,
  type PrewarmRosterAgent,
} from "./runtime-timeline-pool";
import type { OlderLoadOrigin, UseTimelineResult } from "./timeline-view";

const RuntimeTimelinePoolContext = createContext<RuntimeTimelinePool | null>(null);

export function RuntimeTimelinePoolProvider({
  children,
  pool: providedPool,
  classifyMarkdownMetadata,
}: {
  children: ReactNode;
  pool?: RuntimeTimelinePool;
  classifyMarkdownMetadata?: (content: string) => boolean | undefined;
}) {
  const api = useApi();
  const wallNow = useWallNow();
  const isVisible = useDocumentVisible();
  const [ownedPool] = useState<RuntimeTimelinePool>(
    () => providedPool ?? new RuntimeTimelinePool(api, wallNow, undefined, classifyMarkdownMetadata),
  );
  const pool = providedPool ?? ownedPool;

  useEffect(() => {
    pool.setDocumentVisible(isVisible);
  }, [pool, isVisible]);

  useEffect(() => {
    if (providedPool !== undefined) return;
    return () => {
      pool.suspend();
    };
  }, [pool, providedPool]);

  return createElement(RuntimeTimelinePoolContext.Provider, { value: pool }, children);
}

export function useRuntimeTimelinePool(): RuntimeTimelinePool | null {
  return useContext(RuntimeTimelinePoolContext);
}

const ignoreConnection = () => undefined;
const noopSubscribe = () => () => undefined;
const defaultConnectionState = (): UseTimelineResult["connectionState"] => "reconnecting";

export function useRuntimeTimelinePoolStream(enabled: boolean): void {
  const pool = useContext(RuntimeTimelinePoolContext);
  const active = enabled && pool !== null;

  const onTimeline = useCallback(
    (event: TimelineSignal) => {
      pool?.handleTimelineSignal(event);
    },
    [pool],
  );
  const onConnection = useCallback(
    (event: ConnectionEvent) => {
      pool?.handleConnectionEvent(event);
    },
    [pool],
  );
  const onActivity = useCallback(
    (event: SystemEvent) => {
      pool?.handleActivityEvent(event);
    },
    [pool],
  );

  useTimelineSignals(active, onTimeline, onConnection, true);
  useAgentEventStream(onActivity, ignoreConnection, undefined, active, true);
}

export function useRuntimeTimelinePrewarm({
  enabled,
  roster,
  requireLiveSse = false,
}: {
  readonly enabled: boolean;
  readonly roster: readonly PrewarmRosterAgent[];
  readonly requireLiveSse?: boolean;
}): void {
  const pool = useContext(RuntimeTimelinePoolContext);

  const subscribeConnection = useCallback(
    (listener: () => void) => (pool ? pool.subscribeConnection(listener) : noopSubscribe()),
    [pool],
  );
  const getConnectionState = useCallback(
    () => (pool ? pool.getConnectionState() : defaultConnectionState()),
    [pool],
  );
  const connectionState = useSyncExternalStore(
    subscribeConnection,
    getConnectionState,
    defaultConnectionState,
  );

  useEffect(() => {
    pool?.setVisibleRoster(roster);
  }, [pool, roster]);

  const readyToPrewarm = enabled && (!requireLiveSse || connectionState === "open");

  useEffect(() => {
    pool?.setPrewarmEnabled(readyToPrewarm);
  }, [pool, readyToPrewarm]);

  useEffect(() => {
    return () => {
      pool?.setPrewarmEnabled(false);
    };
  }, [pool]);
}

export interface UseRuntimeTimelineOptions {
  readonly isVisible?: boolean;
  readonly showError?: (message: string) => void;
}

export function useRuntimeTimeline(
  agentId: number | null,
  options?: UseRuntimeTimelineOptions,
): UseTimelineResult {
  const api = useApi();
  const wallNow = useWallNow();
  const contextPool = useContext(RuntimeTimelinePoolContext);
  const [fallbackPool] = useState<RuntimeTimelinePool>(
    () => contextPool ?? new RuntimeTimelinePool(api, wallNow),
  );
  const pool = contextPool ?? fallbackPool;
  const ownsPool = contextPool === null;
  const isVisible = options?.isVisible ?? true;
  const showError = options?.showError;

  useEffect(() => {
    if (!ownsPool) return;
    return () => {
      pool.suspend();
    };
  }, [ownsPool, pool]);

  const subscribe = useCallback(
    (listener: () => void) => pool.subscribeView(agentId, listener),
    [pool, agentId],
  );
  const getSnapshot = useCallback(
    () => pool.getView(agentId),
    [pool, agentId],
  );
  const view = useSyncExternalStore(subscribe, getSnapshot, getSnapshot);

  useEffect(() => {
    if (agentId === null) return;
    return pool.select(agentId, { isVisible });
  }, [pool, agentId, isVisible]);

  const onLocalTimeline = useCallback(
    (event: TimelineSignal) => {
      if (event.agent_id !== agentId) return;
      pool.handleTimelineSignal(event);
    },
    [agentId, pool],
  );
  const onLocalConnection = useCallback(
    (event: ConnectionEvent) => {
      pool.handleConnectionEvent(event);
    },
    [pool],
  );
  const onLocalActivity = useCallback(
    (event: SystemEvent) => {
      if (event.agent_id !== agentId) return;
      pool.handleActivityEvent(event);
    },
    [agentId, pool],
  );
  useTimelineSignals(ownsPool && agentId !== null, onLocalTimeline, onLocalConnection);
  useAgentEventStream(onLocalActivity, ignoreConnection, undefined, ownsPool && agentId !== null);

  const [readerOriginAgent, setReaderOriginAgent] = useState<number | null>(null);

  const retryTimeline = useCallback(() => {
    if (agentId !== null) pool.rehydrate(agentId);
  }, [pool, agentId]);
  const loadOlder = useCallback((origin: OlderLoadOrigin) => {
    if (agentId !== null) {
      setReaderOriginAgent(origin === "reader" ? agentId : null);
      pool.loadOlder(
        agentId,
        showError === undefined
          ? undefined
          : (err) => showError(`Failed to load older messages: ${errMsg(err)}`),
      );
    }
  }, [pool, agentId, showError]);
  const cancelBackgroundOlderLoad = useCallback(
    () => (agentId !== null ? pool.cancelOlder(agentId) : false),
    [pool, agentId],
  );
  const loadAround = useCallback(
    (seq: string) => {
      if (agentId !== null) pool.loadAround(agentId, seq);
    },
    [pool, agentId],
  );

  const ready = view.ready;
  const error = view.error;
  const loadingOlder = view.loadingOlder;
  return {
    items: view.items,
    compactBuffer: view.compactBuffer,
    liveCompact: view.liveCompact,
    streamingCode: view.streamingCode,
    connectionState: view.connectionState,
    turnActive: view.working,
    activeTurnStartedAt: view.activeTurnStartedAt,
    serverClockOffsetMs: view.serverClockOffsetMs,
    sourceReady: ready,
    prewarming: pool.isPrewarming(agentId),
    historyUnmigrated: view.historyUnmigrated,
    sourceFresh: view.fresh && isVisible,
    isLoading: !ready && error === null,
    error,
    isFetching: !ready && error === null,
    retryTimeline,
    hasMoreOlder: view.hasMoreOlder,
    loadingOlder,
    readerLoadingOlder: loadingOlder && readerOriginAgent === agentId,
    loadOlder,
    loadAround,
    cancelBackgroundOlderLoad,
  };
}
