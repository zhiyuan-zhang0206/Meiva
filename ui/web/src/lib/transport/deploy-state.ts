import { createContext, useContext } from "react";

import type { HttpTransport } from "./transport";

export const RELEASE_HEADER = "X-Meiva-Release";

interface DeploySnapshot {
  readonly phase: "ready" | "updating" | "reconnecting" | "updated";
  readonly release: string | null;
  readonly retry: boolean;
  readonly hasDraft: boolean;
}

export function createDeployState(initialRelease: string | null = null) {
  let loadedRelease = initialRelease;
  let snapshot: DeploySnapshot = { phase: "ready", release: null, retry: false, hasDraft: false };
  const listeners = new Set<() => void>();

  function set(patch: Partial<DeploySnapshot>) {
    const next = { ...snapshot, ...patch };
    if (next.phase === snapshot.phase && next.release === snapshot.release && next.retry === snapshot.retry &&
        next.hasDraft === snapshot.hasDraft) return;
    snapshot = next;
    for (const listener of listeners) listener();
  }

  function connected() {
    if (snapshot.retry) set({ phase: "ready", retry: false });
  }

  function disconnected() {
    if (snapshot.phase === "updated") return;
    set({ phase: snapshot.phase === "updating" ? "updating" : "reconnecting", retry: true });
  }

  function observeRelease(response: Response, previous: string | null) {
    const release = response.headers.get(RELEASE_HEADER);
    if (release && release !== "unknown") {
      loadedRelease ??= release;
      if (release !== loadedRelease) set({ phase: "updated", release, retry: false });
      else if (previous !== null && previous === snapshot.release) set({ phase: "ready", release: null });
    } else if ([502, 503, 504].includes(response.status) && !release) {
      disconnected();
    }
  }

  return {
    getSnapshot: () => snapshot,
    subscribe: (listener: () => void) => {
      listeners.add(listener);
      return () => { listeners.delete(listener); };
    },
    connected,
    disconnected,
    updating() {
      if (snapshot.phase !== "updated") set({ phase: "updating", retry: false });
    },
    failedAsset: () => {
      if (snapshot.phase !== "updated") set({ phase: "updated", retry: false });
    },
    setDraft(hasDraft: boolean) {
      set({ hasDraft });
    },
    observe(http: HttpTransport): HttpTransport {
      return {
        async fetch(path, init) {
          const previous = snapshot.release;
          try {
            const response = await http.fetch(path, init);
            if (!init.signal?.aborted) observeRelease(response, previous);
            return response;
          } catch (error) {
            if (!init.signal?.aborted) disconnected();
            throw error;
          }
        },
      };
    },
  };
}

export type DeployState = ReturnType<typeof createDeployState>;
export const DeployStateContext = createContext<DeployState | null>(null);
export const useDeployState = () => useContext(DeployStateContext);
