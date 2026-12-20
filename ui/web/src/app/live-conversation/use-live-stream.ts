"use client";

import { useEffect, useEffectEvent, useState } from "react";

import type { BackendTimelineItem } from "@/lib/contracts/types";
import { ApiError } from "@/lib/transport/api";
import type { LiveChatClient, LiveChatFrame } from "@/lib/transport/host/live";
import type { LiveChatAgent } from "@/lib/transport/host/live-wire";

import { rawLiveWorkItemId } from "./timeline-keys";

type Draft = Extract<LiveChatFrame, { kind: "draft" }>["draft"];

export function useLiveStream(
  row: LiveChatAgent | undefined,
  client: LiveChatClient,
  refresh: () => Promise<void>,
  refreshRoster: () => void,
  wallNow: () => number,
): Draft {
  const scope = row && `${row.node}:${row.agent}`;
  const [sample, setSample] = useState<{ scope: string; client: LiveChatClient; draft: Draft }>();
  const read = useEffectEvent(refresh);
  const roster = useEffectEvent(refreshRoster);
  const watch = useEffectEvent((signal: AbortSignal, emit: (frame: LiveChatFrame) => void, onActivity: () => void) => {
    if (!row) throw new Error("Missing live Chat grant.");
    return client.watch(row, signal, emit, onActivity);
  });

  useEffect(() => {
    if (scope === undefined) return;
    const currentScope = scope;
    let attempt: AbortController | undefined;
    let retry: ReturnType<typeof setTimeout> | undefined;
    let failures = 0;
    let lastFrame = wallNow();
    let suspended = document.visibilityState === "hidden";
    const clear = () => setSample(undefined);

    function reset() {
      attempt?.abort();
      attempt = undefined;
      clearTimeout(retry);
      clear();
    }

    async function connect() {
      reset();
      if (suspended) return;
      const controller = new AbortController();
      attempt = controller;
      const { signal } = controller;
      let queued = false;
      let refreshing = false;
      let latest: Draft = null;
      const show = () => setSample({ scope: currentScope, client, draft: latest });

      async function refreshSnapshot() {
        queued = true;
        if (refreshing) return;
        refreshing = true;
        try {
          while (queued && !signal.aborted) {
            queued = false;
            await read();
          }
          if (!signal.aborted) show();
        } catch {
          if (!signal.aborted) reconnect();
        } finally {
          refreshing = false;
        }
      }

      let attached = false;
      function onFrame(frame: LiveChatFrame) {
        if (signal.aborted) return;
        failures = 0;
        if (frame.kind === "snapshot_invalidated") {
          attached = true;
          latest = null;
          clear();
          void refreshSnapshot();
        } else {
          latest = frame.draft;
          if (attached && !refreshing) show();
        }
      }

      try {
        lastFrame = wallNow();
        await watch(signal, onFrame, () => {
          const now = wallNow();
          if (now - lastFrame >= 25_000) throw new Error("Live Chat transport paused.");
          lastFrame = now;
        });
        signal.throwIfAborted();
      } catch (error: unknown) {
        if (signal.aborted) return;
        if (error instanceof ApiError && [401, 403, 404, 405, 409].includes(error.status)) {
          reset();
          roster();
          return;
        }
      }
      reconnect();
    }

    function reconnect() {
      reset();
      if (!suspended) retry = setTimeout(() => void connect(), Math.min(1_000 * 2 ** failures++, 20_000));
    }

    function resume() {
      suspended = document.visibilityState === "hidden";
      void connect();
    }

    function hide() {
      suspended = true;
      reset();
    }

    function focus() {
      if (!suspended && (attempt === undefined || wallNow() - lastFrame >= 25_000)) resume();
    }

    document.addEventListener("visibilitychange", resume);
    window.addEventListener("pagehide", hide);
    window.addEventListener("pageshow", resume);
    window.addEventListener("online", resume);
    window.addEventListener("focus", focus);
    void connect();
    return () => {
      attempt?.abort();
      clearTimeout(retry);
      document.removeEventListener("visibilitychange", resume);
      window.removeEventListener("pagehide", hide);
      window.removeEventListener("pageshow", resume);
      window.removeEventListener("online", resume);
      window.removeEventListener("focus", focus);
    };
  }, [scope, client, wallNow]);

  return sample?.scope === scope && sample?.client === client ? sample.draft : null;
}

export function draftTimelineItems(draft: Draft, committed: readonly BackendTimelineItem[]): BackendTimelineItem[] {
  if (draft === null) return [];
  const present = new Set<string>();
  for (const item of committed) {
    present.add(item.item_id);
    const rawId = rawLiveWorkItemId(item.item_id);
    if (rawId !== null) present.add(rawId);
  }
  return [
    ...draft.work.filter((item) => !present.has(item.id)).map((item) => ({ ...item, visible: false })),
    ...draft.blocks.filter((block) => !present.has(block.id)).map((block) => ({
      id: `host-live-draft:${draft.turn}:${block.id}`,
      kind: "agent_chat" as const,
      text: block.text,
      visible: true,
      started_at: null,
      ended_at: null,
    })),
  ].map((item) => ({
    item_id: item.id,
    kind: item.kind,
    payload: item.text,
    source: null,
    inbound_id: null,
    created_at: null,
    started_at: item.started_at,
    ended_at: item.ended_at,
    show_timestamp: false,
    partial: true,
    user_facing: item.visible,
    runtimeQuoteEligible: false,
  }));
}
