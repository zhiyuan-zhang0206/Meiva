import { createContext, useContext } from "react";

import type { HttpTransport } from "./transport";

export const RELEASE_HEADER = "X-Meiva-Release";

type DraftState = "empty" | "saved" | "unsaved" | "attachments";

export function createDeployState(initialRelease: string | null = null) {
  let loadedRelease = initialRelease;
  let snapshot: { readonly refreshAvailable: boolean; readonly draft: DraftState } =
    { refreshAvailable: false, draft: "empty" };
  const listeners = new Set<() => void>();

  function set(refreshAvailable: boolean, draft: DraftState) {
    if (snapshot.refreshAvailable === refreshAvailable && snapshot.draft === draft) return;
    snapshot = { refreshAvailable, draft };
    for (const listener of listeners) listener();
  }

  return {
    getSnapshot: () => snapshot,
    subscribe: (listener: () => void) => {
      listeners.add(listener);
      return () => { listeners.delete(listener); };
    },
    failedAsset: () => set(true, snapshot.draft),
    setDraft(draft: DraftState) {
      set(snapshot.refreshAvailable, draft);
    },
    observe(http: HttpTransport): HttpTransport {
      return {
        async fetch(path, init) {
          const response = await http.fetch(path, init);
          const release = response.headers.get(RELEASE_HEADER);
          if (!init.signal?.aborted && release && release !== "unknown") {
            loadedRelease ??= release;
            if (release !== loadedRelease) set(true, snapshot.draft);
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
