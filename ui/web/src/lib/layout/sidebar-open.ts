// meiva:note
// Open/closed is a view state of this browser, like the right panel's open state
// (lib/context/context-panel-open.ts) and the column widths beside it
// (lib/layout/panel-layout-storage.ts), not a preference to sync across devices:
// collapsing the left sidebar is a local workspace toggle and the header button
// reopens it. Read through useSyncExternalStore so the server snapshot is the
// default and hydration never disagrees with the first paint.
//
// The value lives in the browser port's local storage, whose read answers which
// of three things happened: a stored value is the truth; `absent` (nobody chose
// on this browser yet) opens the sidebar, which is its product default; and
// `unavailable` (a frame with no storage — a server render, or a browser that
// refuses site data) leaves the page view's own choice standing in, so toggling
// still works for as long as the tab lives.
// meiva:link ui/web/src/docs/frontend-state/frontend-state.md

import { useCallback, useSyncExternalStore } from "react";

import type { BrowserStorage } from "@/lib/browser/browser";
import { useBrowser } from "@/lib/browser/browser-provider";

const SIDEBAR_OPEN_KEY = "meiva.home.sidebarOpen";

const pageView: { choice: boolean | undefined } = { choice: undefined };

const listeners = new Set<() => void>();

export function readSidebarOpen(storage: BrowserStorage): boolean {
  const stored = storage.read(SIDEBAR_OPEN_KEY);
  switch (stored.state) {
    case "found":
      return stored.value !== "0";
    case "absent":
      return pageView.choice ?? true;
    case "unavailable":
      return pageView.choice ?? true;
  }
}

export function writeSidebarOpen(storage: BrowserStorage, open: boolean): void {
  pageView.choice = open;
  storage.write(SIDEBAR_OPEN_KEY, open ? "1" : "0");
  for (const listener of listeners) listener();
}

export function useSidebarOpen(): [open: boolean, setOpen: (open: boolean) => void] {
  const browser = useBrowser();
  const storage = browser.local;
  const open = useSyncExternalStore(
    (listener) => {
      listeners.add(listener);
      return () => listeners.delete(listener);
    },
    () => readSidebarOpen(storage),
    () => true,
  );
  const setOpen = useCallback(
    (next: boolean) => {
      writeSidebarOpen(storage, next);
    },
    [storage],
  );
  return [open, setOpen];
}
