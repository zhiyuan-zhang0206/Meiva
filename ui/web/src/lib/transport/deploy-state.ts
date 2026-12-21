import { createContext, useContext } from "react";

import type { HttpTransport } from "./transport";

export const RELEASE_HEADER = "X-Meiva-Release";
export const DEPLOY_RELOAD_KEY_PREFIX = "meiva-deploy-reload:";

export type DeployDraftState = "empty" | "saved" | "unsaved" | "attachments";

export interface DeploySnapshot {
  readonly refreshAvailable: boolean;
  readonly draft: DeployDraftState;
  readonly targetRelease: string | null;
  readonly loadedRelease: string | null;
}

export function deployReloadKey(
  snapshot: Pick<DeploySnapshot, "targetRelease" | "loadedRelease">,
): string {
  return snapshot.targetRelease !== null
    ? `${DEPLOY_RELOAD_KEY_PREFIX}${snapshot.targetRelease}`
    : `${DEPLOY_RELOAD_KEY_PREFIX}asset:${snapshot.loadedRelease ?? "unknown"}`;
}

export function createDeployState(initialRelease: string | null = null) {
  let loadedRelease = initialRelease;
  let snapshot: DeploySnapshot = {
    refreshAvailable: false,
    draft: "empty",
    targetRelease: null,
    loadedRelease,
  };
  const listeners = new Set<() => void>();

  function set(
    refreshAvailable: boolean,
    draft: DeployDraftState,
    targetRelease: string | null = snapshot.targetRelease,
  ) {
    if (
      snapshot.refreshAvailable === refreshAvailable &&
      snapshot.draft === draft &&
      snapshot.targetRelease === targetRelease &&
      snapshot.loadedRelease === loadedRelease
    ) return;
    snapshot = { refreshAvailable, draft, targetRelease, loadedRelease };
    for (const listener of listeners) listener();
  }

  return {
    getSnapshot: () => snapshot,
    subscribe: (listener: () => void) => {
      listeners.add(listener);
      return () => { listeners.delete(listener); };
    },
    failedAsset: () => set(true, snapshot.draft, snapshot.targetRelease),
    setDraft(draft: DeployDraftState) {
      set(snapshot.refreshAvailable, draft, snapshot.targetRelease);
    },
    observe(http: HttpTransport): HttpTransport {
      return {
        async fetch(path, init) {
          const response = await http.fetch(path, init);
          const release = response.headers.get(RELEASE_HEADER);
          if (!init.signal?.aborted && release && release !== "unknown") {
            loadedRelease ??= release;
            if (release !== loadedRelease) set(true, snapshot.draft, release);
          }
          return response;
        },
      };
    },
  };
}

export type DeployState = ReturnType<typeof createDeployState>;
export const DeployStateContext = createContext<DeployState | null>(null);
export const useDeployState = () => useContext(DeployStateContext);
