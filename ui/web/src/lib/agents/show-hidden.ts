// meiva:note
// Whether hidden conversations are listed is a view state of this browser, like
// the sidebar's open state (lib/layout/sidebar-open.ts).
// meiva:link ui/web/src/docs/frontend-state/frontend-state.md

import { useCallback, useSyncExternalStore } from "react";

import { useBrowser } from "@/lib/browser/browser-provider";

const SHOW_HIDDEN_KEY = "meiva.home.showHiddenAgents";

// Holds the choice where the browser refuses site data.
const pageView = { choice: false };

const listeners = new Set<() => void>();

export function useShowHiddenAgents(): [show: boolean, setShow: (show: boolean) => void] {
  const storage = useBrowser().local;
  const show = useSyncExternalStore(
    (listener) => {
      listeners.add(listener);
      return () => listeners.delete(listener);
    },
    () => {
      const stored = storage.read(SHOW_HIDDEN_KEY);
      if (stored.state === "unavailable") return pageView.choice;
      return stored.state === "found" && stored.value === "1";
    },
    () => false,
  );
  const setShow = useCallback(
    (next: boolean) => {
      pageView.choice = next;
      storage.write(SHOW_HIDDEN_KEY, next ? "1" : "0");
      for (const listener of listeners) listener();
    },
    [storage],
  );
  return [show, setShow];
}
