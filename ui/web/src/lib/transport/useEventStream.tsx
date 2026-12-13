"use client";

// Profile-shared basic, detail, and alert streams use one visible leader's
// EventSources. Providers retain their per-page fold and subscriber contracts.
// Hidden pages leave the transport and reconcile authoritative reads on open.
// Alerts have a separate domain provider. Frames may contain a single event or
// a batch; batch consumers fold one frame in one state update.

import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from "react";

import { trackTransport } from "./api-base";
import { useFoldOwner } from "../fold/owner";
import { createSseTimers, reopenIfClosed } from "./sse-lifecycle";
import { classifySystemFrame, nextParseFailures, readTimelineSignal, selectedAgentEvents } from "./sse-frames";
import { readyStateKind, type SseChannel, type SseListener } from "./stream/sse-plan";
import type { ProfileSseTransport } from "./stream/sse-share";
import { useStreamHub } from "./transport-context";
import type { EventSourceHandle } from "./transport";
import type { ConnectionEvent, SystemEvent, TimelineSignal } from "../contracts/types";

export type { ConnectionEvent } from "../contracts/types";

// Half-dead-connection watchdog window. The server emits a heartbeat data
// frame after ~15s of silence (so `onmessage` sees liveness even when no
// business events flow), so under a healthy connection a frame arrives at
// least every ~15s. 45s with NO frame at all (not even a heartbeat) means
// the socket is wedged: a graceful server restart or a proxy hop that
// stayed OPEN but stopped delivering. EventSource's own onerror can't see
// this (readyState stays OPEN), so we detect it ourselves and force a
// clean reopen via bumpReconnect().
const WATCHDOG_MS = 45_000;

// SSE-connect-failure retry. EventSource auto-retries a *transient* network
// drop on its own (readyState → CONNECTING, onerror fires repeatedly), but on a
// non-2xx *response* — a 503 while the cluster is paused for a rollout or a 500 —
// it gives up permanently (readyState → CLOSED, onerror fires once and never
// again). A 401/403 stops through the session probe below; transient failures get
// a capped exponential backoff, single-flight (never stack timers), and reset the
// backoff on a successful open.
const RECONNECT_BASE_MS = 1_000;
const RECONNECT_MAX_MS = 30_000;

export interface SseRuntime {
  authStatus: "loading" | "authenticated" | "unauthenticated";
  isVisible: boolean;
  snapshotOnly?: boolean;
  activeId: number | null;
  reconnectNonce: number;
  bumpReconnect: () => void;
  mergedChannels: readonly SseChannel[];
}

export const SseRuntimeContext = createContext<SseRuntime | null>(null);

function useSseRuntime(): SseRuntime {
  const runtime = useContext(SseRuntimeContext);
  if (!runtime) throw new Error("SSE providers require SseRuntimeContext");
  return runtime;
}

interface Subscriber {
  system: (ev: SystemEvent) => void;
  conn: (ev: ConnectionEvent) => void;
  /** Frame-batch delivery (optional): when present, ONE SSE frame's events
   * arrive in a single call instead of one `system` call per event. The
   * high-rate all-events stream carries the active agent's deltas batched at
   * up to 10 frames/s; a batch subscriber folds a whole frame inside one
   * store update — one notification + one render per frame instead of one
   * per event (the storm that janked the home page while busy agents
   * streamed). Subscribers without it keep the per-event contract. When
   * present, `system` is not called for that subscriber. */
  systemBatch?: (events: SystemEvent[]) => void;
  timeline?: (event: TimelineSignal) => void;
  allAgents?: boolean;
}

export interface EventStreamSubscribeOptions {
  readonly allAgents?: boolean;
}

export interface EventStreamContextValue {
  subscribe: (
    onSystem: (ev: SystemEvent) => void,
    onConnection: (ev: ConnectionEvent) => void,
    onSystemBatch?: (events: SystemEvent[]) => void,
    onTimeline?: (event: TimelineSignal) => void,
    options?: EventStreamSubscribeOptions,
  ) => () => void;
}

// meiva:note
// Fans one shared or legacy SSE channel into the unchanged subscriber API.
// `onOpenChange` drives the global Provider's e2e-ready marker. A cluster-update
// reconnect bump re-runs the effect; the leader replaces its source and the open
// that follows reconciles missed events. Unauthenticated or hidden pages keep the
// connection closed, because EventSource cannot send an Authorization header and
// an unauthenticated GET would only feed a retry storm. A legacy source that the
// server closes is probed once: an invalid session stops, anything else retries
// with capped exponential backoff.
// meiva:link ui/web/src/docs/frontend-data-flow/frontend-data-flow.md
interface SseConnectionResult {
  subscribe: EventStreamContextValue["subscribe"];
  sseOpen: boolean;
}

function useSseConnection(
  path: string | null,
  channel: SseChannel,
  activeId: number | null,
  { authStatus, isVisible, reconnectNonce, bumpReconnect, mergedChannels, snapshotOnly }: SseRuntime,
  timeline = false,
  visible = false,
  pinnedId: number | null = null,
  enabled = true,
): SseConnectionResult {
  const subscribersRef = useRef<Set<Subscriber>>(new Set());
  const [sseOpen, setSseOpen] = useState(false);
  const hub = useStreamHub();
  // Legacy-only CLOSED retry, separate from the global reconnect lever.
  const [retryNonce, setRetryNonce] = useState(0);
  const failCountRef = useRef(0);
  const lastReconnectNonce = useRef(reconnectNonce);
  const activeIdRef = useRef(activeId);
  const interestId = visible ? pinnedId : activeId;
  const interestIdRef = useRef(interestId);
  const transportBindingRef = useRef<{ transport: ProfileSseTransport; listener: SseListener } | null>(null);

  useEffect(() => {
    activeIdRef.current = activeId;
  }, [activeId]);

  useEffect(() => {
    interestIdRef.current = interestId;
    if (!visible) return;
    const binding = transportBindingRef.current;
    if (binding !== null) {
      binding.transport.setInterest(binding.listener, interestId);
    }
  }, [visible, interestId]);

  const connectionPath = visible ? null : path;
  const connectionActiveId = visible ? null : activeId;

  useEffect(() => {
    if (snapshotOnly || !enabled || authStatus !== "authenticated" || !isVisible) {
      lastReconnectNonce.current = reconnectNonce;
      return;
    }
    // meiva:note
    // Browser resources are acquired after commit, never during SSR or an abandoned render.
    const transport = hub.transportFor(mergedChannels, { timeline, visible });
    if (!transport && connectionPath === null) return;
    const mode = hub.modeEventOnce();
    if (mode !== null) trackTransport("sse-transport", mode);
    // meiva:note
    // Consecutive parse failures within one connection: the backend validates
    // every frame, so repeated parse errors mean the transport is corrupting
    // frames and the third forces a backoff reopen.
    let parseFailures = 0;
    let es: EventSourceHandle | null = null;
    if (!transport) {
      if (connectionPath === null) throw new Error("legacy SSE path missing");
      es = hub.openLegacy(connectionPath);
    }

    const timers = createSseTimers({
      failCount: failCountRef,
      watchdogMs: WATCHDOG_MS,
      reconnectBaseMs: RECONNECT_BASE_MS,
      reconnectMaxMs: RECONNECT_MAX_MS,
    });
    const notifyAll = (event: ConnectionEvent) => {
      for (const sub of subscribersRef.current) sub.conn(event);
    };
    const reopenLegacy = () => setRetryNonce((n) => n + 1);
    const armWatchdog = () => timers.armWatchdog(() => {
      notifyAll({ type: "reconnecting" });
      if (transport) transport.restart(channel);
      else bumpReconnect();
    });

    const warnedMissingDraftStartedAt = new Set<number>();
    const warnMissingDraftStartedAt = (agentId: number) => {
      if (warnedMissingDraftStartedAt.has(agentId)) return;
      warnedMissingDraftStartedAt.add(agentId);
      hub.transport.diagnostics.warn(`[sse] dropping timeline_draft missing started_at (agent ${agentId})`);
    };
    const handleOpen = () => {
      if (timers.isDisposed()) return;
      timers.resetBackoff();
      setSseOpen(true);
      armWatchdog();
      notifyAll({ type: "open" });
    };
    const handleFrame = (raw: string) => {
      if (timers.isDisposed()) return;
      armWatchdog();
      const frame = classifySystemFrame(raw);
      if (frame.kind === "heartbeat") return;
      if (frame.kind === "malformed") {
        notifyAll({ type: "parse-failed", raw, error: frame.error });
        const failures = nextParseFailures(parseFailures);
        parseFailures = failures.failures;
        if (!failures.reopen) return;
        if (transport) {
          if (transport.isLeader()) transport.restart(channel, true);
          return;
        }
        if (es === null) throw new Error("legacy EventSource unavailable", { cause: frame.error });
        es.close();
        timers.scheduleReopen(reopenLegacy);
        return;
      }

      const currentActiveId = activeIdRef.current;
      const allBusiness = frame.events.filter(
        (event) => event.role !== "timeline_head" && event.role !== "timeline_draft",
      );
      // The leader relays the union/multiplex detail feed. Preserve each tab's
      // selected-agent stream contract for single-agent subscribers while
      // letting multiplex pool subscribers (`allAgents: true`) inspect every agent.
      const selectedBusiness = transport && channel === "systemAll"
        ? selectedAgentEvents(allBusiness, currentActiveId)
        : allBusiness;
      const allSignals = timeline
        ? frame.events
            .map((event) => readTimelineSignal(event, warnMissingDraftStartedAt))
            .filter((event) => event !== null)
        : [];
      const selectedSignals = transport && channel === "systemAll"
        ? allSignals.filter((event) => event.agent_id === currentActiveId)
        : allSignals;

      // Isolate subscriber failures; batch subscribers receive one call per frame.
      for (const sub of subscribersRef.current) {
        try {
          const signals = sub.allAgents ? allSignals : selectedSignals;
          const business = sub.allAgents ? allBusiness : selectedBusiness;
          for (const event of signals) sub.timeline?.(event);
          if (business.length === 0) continue;
          if (sub.systemBatch) {
            sub.systemBatch(business);
          } else {
            for (const event of business) {
              sub.system(event);
            }
          }
        } catch (subErr) {
          hub.transport.diagnostics.error("[useSseConnection] subscriber threw while folding an event", subErr);
        }
      }
    };
    if (transport) {
      const listener: SseListener = {
        onFrame: handleFrame,
        onGap: () => handleOpen(),
        onState: (state) => {
          if (timers.isDisposed()) return;
          if (state === "open") {
            handleOpen();
          } else {
            if (state === "closed") {
              timers.clearWatchdog();
            }
            notifyAll({ type: state });
          }
        },
      };
      const unsubscribe = transport.subscribe(
        channel,
        listener,
        visible ? interestIdRef.current : connectionActiveId,
      );
      transportBindingRef.current = { transport, listener };
      if (lastReconnectNonce.current !== reconnectNonce) transport.restart(channel);
      lastReconnectNonce.current = reconnectNonce;
      return () => {
        if (transportBindingRef.current?.listener === listener) {
          transportBindingRef.current = null;
        }
        setSseOpen(false);
        timers.dispose();
        unsubscribe();
      };
    }

    if (es === null) throw new Error("legacy EventSource unavailable");
    const source = es;
    source.onopen = handleOpen;
    source.onmessage = (event) => handleFrame(
      typeof event.data === "string" ? event.data : "[non-string SSE payload]",
    );
    source.onerror = () => {
      if (timers.isDisposed()) return;
      const kind = readyStateKind(source.readyState);
      if (kind === "closed") notifyAll({ type: "closed" });
      else if (kind === "connecting") notifyAll({ type: "reconnecting" });
      reopenIfClosed(source, hub.session, timers, reopenLegacy);
    };

    return () => {
      setSseOpen(false);
      timers.dispose();
      source.close();
    };
    // meiva:note
    // connectionPath + connectionActiveId + authStatus + reconnectNonce + retryNonce are the
    // levers (retryNonce is the local connect-failure backoff). In visible multiplex mode
    // connectionPath and connectionActiveId stay null so agent switches never tear down the socket.
  }, [connectionPath, channel, connectionActiveId, isVisible, mergedChannels, authStatus, snapshotOnly, reconnectNonce, retryNonce,
    bumpReconnect, subscribersRef, hub, timeline, visible, enabled]);

  const subscribe = useSubscribe(subscribersRef);
  const canConnect = enabled && authStatus === "authenticated" && isVisible;
  return { subscribe, sseOpen: canConnect && sseOpen };
}

/** Mint a stable `subscribe(onSystem, onConn)` over a subscriber Set. */
function useSubscribe(
  subscribersRef: React.RefObject<Set<Subscriber>>,
): EventStreamContextValue["subscribe"] {
  return useCallback(
    (onSystem, onConnection, onSystemBatch, onTimeline, options) => {
      const handler: Subscriber = {
        system: onSystem,
        conn: onConnection,
        systemBatch: onSystemBatch,
        timeline: onTimeline,
        allAgents: options?.allAgents,
      };
      subscribersRef.current.add(handler);
      return () => {
        subscribersRef.current.delete(handler);
      };
    },
    [subscribersRef],
  );
}

function useSubscribeEffect(
  ctx: EventStreamContextValue | null,
  hookName: string,
  providerName: string,
  onSystemEvent: (event: SystemEvent) => void,
  onConnectionEvent: (ev: ConnectionEvent) => void,
  onSystemBatch?: (events: SystemEvent[]) => void,
  enabled = true,
  allAgents = false,
): void {
  if (!ctx) {
    throw new Error(`${hookName} must be used inside <${providerName}>`);
  }
  useEffect(() => {
    if (!enabled) return;
    return ctx.subscribe(
      onSystemEvent,
      onConnectionEvent,
      onSystemBatch,
      undefined,
      allAgents ? { allAgents: true } : undefined,
    );
  }, [ctx, onSystemEvent, onConnectionEvent, onSystemBatch, enabled, allAgents]);
}

// ---------------------------------------------------------------------------
// Global broadcast — cross-agent, low-frequency GLOBAL_ROLES for all agents.
// ---------------------------------------------------------------------------

export const EventStreamContext = createContext<EventStreamContextValue | null>(null);

/**
 * Provider for the global `/api/system` broadcast. The profile leader's
 * EventSource serves all visible pages; this page leaves while hidden.
 * Renders an `sse-ready` marker once OPEN — e2e tests
 * (`page.wait_for_selector('[data-testid="sse-ready"]')`) gate on it before
 * interacting, so SSE-driven UI isn't raced.
 */
export function EventStreamProvider({
  children,
}: {
  children: React.ReactNode;
}) {
  // Reopening reconciles any events missed while the page was hidden.
  const runtime = useSseRuntime();
  const { subscribe, sseOpen } = useSseConnection(
    runtime.isVisible ? "/api/system" : null,
    "system",
    null,
    runtime,
  );

  // ── The fold (R4 layer 1): ONE subscriber owns every domain's snapshot×SSE
  // reconciliation — applyEvent folds system events into the query cache, and
  // the connection "open" handler runs the central reconnect reconcile
  // (invalidate all queries — events missed during a disconnect gap are
  // repaired wholesale). This replaced the per-hook folding skeletons
  // (useAgentsCacheSync and friends); hooks only read their keys now.
  const fold = useFoldOwner();

  // Subscribe the fold — it outlives every per-page subscriber (the connection
  // persists across navigation), so no lifecycle event is dropped while no page
  // reader is mounted. Standard effect: on dependency change React runs the
  // cleanup (unsubscribe) BEFORE the new setup (subscribe), so a re-render can
  // never leave the fold unsubscribed. The ref-guarded "subscribe once" variant
  // did exactly that — after the first cleanup it early-returned and the fold
  // stayed unsubscribed forever (Task #1033). useFoldOwner returns a stable
  // object, so in practice this effect runs once.
  useEffect(() => {
    return subscribe(fold.onSystemEvent, fold.onConnectionEvent);
  }, [subscribe, fold]);

  // value reference is stable (subscribe is from useCallback) — consumers
  // using useEffect deps don't trigger unnecessary unsubscribe/resubscribe
  // on Provider re-render.
  return (
    <EventStreamContext.Provider value={{ subscribe }}>
      {children}
      {sseOpen ? <div data-testid="sse-ready" className="hidden" aria-hidden /> : null}
    </EventStreamContext.Provider>
  );
}


/**
 * Subscribe to the global broadcast. Must be called inside
 * `<EventStreamProvider>`.
 *
 * `onConnectionEvent` is required — do not let silent failure sneak
 * back through a default fallback. Callers that don't care about
 * connection state must still pass an explicit noop with a comment
 * explaining why.
 */
export function useEventStream(
  onSystemEvent: (event: SystemEvent) => void,
  onConnectionEvent: (ev: ConnectionEvent) => void,
): void {
  const ctx = useContext(EventStreamContext);
  useSubscribeEffect(ctx, "useEventStream", "EventStreamProvider", onSystemEvent, onConnectionEvent);
}

// ---------------------------------------------------------------------------
// Active-agent events — full roles, throttled + authenticated-only.
// ---------------------------------------------------------------------------

export const AgentEventStreamContext = createContext<EventStreamContextValue | null>(null);

/** The detailed feed belongs exclusively to the selected, visible agent. */
const TIMELINE_CHANNELS = ["systemAll"] as const;

export function AgentEventStreamProvider({
  children,
  timeline = false,
  visible = false,
  pinnedAgentId = null,
  presentedAgentId,
  enabled = true,
}: {
  children: React.ReactNode;
  timeline?: boolean;
  visible?: boolean;
  pinnedAgentId?: number | null;
  presentedAgentId?: number | null;
  enabled?: boolean;
}) {
  const runtime = useSseRuntime();
  const { isVisible } = runtime;
  const activeId = presentedAgentId === undefined ? runtime.activeId : presentedAgentId;
  const path = enabled && !visible && isVisible && activeId !== null
    ? `/api/system/all?agents=${activeId}`
    : null;
  const { subscribe } = useSseConnection(
    path,
    "systemAll",
    activeId,
    timeline || visible ? { ...runtime, mergedChannels: TIMELINE_CHANNELS } : runtime,
    timeline,
    visible,
    pinnedAgentId,
    enabled,
  );

  const value = useMemo(() => ({ subscribe }), [subscribe]);
  return (
    <AgentEventStreamContext.Provider value={value}>
      {children}
    </AgentEventStreamContext.Provider>
  );
}

/**
 * Subscribe to the all-events throttled broadcast. Must be called inside
 * `<AgentEventStreamProvider>`. Same `onConnectionEvent`-required contract
 * as useEventStream. The stream carries the active agent plus system-level
 * events; consumers still filter internally via isEventForThread / role checks.
 */
export function useAgentEventStream(
  onSystemEvent: (event: SystemEvent) => void,
  onConnectionEvent: (ev: ConnectionEvent) => void,
  onSystemEventBatch?: (events: SystemEvent[]) => void,
  enabled = true,
  allAgents = false,
): void {
  const ctx = useContext(AgentEventStreamContext);
  useSubscribeEffect(
    ctx,
    "useAgentEventStream",
    "AgentEventStreamProvider",
    onSystemEvent,
    onConnectionEvent,
    onSystemEventBatch,
    enabled,
    allAgents,
  );
}


const ignoreBusinessEvent = () => undefined;

export function useTimelineSignals(
  enabled: boolean,
  onTimeline: (event: TimelineSignal) => void,
  onConnection: (event: ConnectionEvent) => void,
  allAgents = false,
): void {
  const ctx = useContext(AgentEventStreamContext);
  useEffect(() => {
    if (!enabled) return;
    if (ctx === null) throw new Error("Timeline signals require the active-agent stream");
    return ctx.subscribe(
      ignoreBusinessEvent,
      onConnection,
      undefined,
      onTimeline,
      allAgents ? { allAgents: true } : undefined,
    );
  }, [ctx, enabled, onConnection, onTimeline, allAgents]);
}
