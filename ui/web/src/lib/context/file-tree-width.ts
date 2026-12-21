// meiva:note
// Width of the right-hand workspace file tree is a view state of this browser,
// like the panel's open state (lib/context/context-panel-open.ts) and the column
// splits beside it (lib/layout/panel-layout-storage.ts), not a preference to
// sync across devices. Read through useSyncExternalStore so the server snapshot
// is the default and hydration never disagrees with the first paint.
//
// `found` returns the clamped stored width; `absent` returns the default width
// (no choice saved on this browser yet); `unavailable` (SSR or blocked storage)
// falls back to the in-memory page choice so dragging still works for the tab's
// lifetime.
// meiva:link ui/web/src/docs/frontend-state/shared-context/shared-context.md

import { useCallback, useSyncExternalStore } from "react";

import type { BrowserStorage } from "@/lib/browser/browser";
import { useBrowser } from "@/lib/browser/browser-provider";

const FILE_TREE_WIDTH_KEY = "meiva.home.fileTreeWidth";

export const FILE_TREE_DEFAULT_WIDTH = 224;
export const FILE_TREE_MIN_WIDTH = 160;
export const FILE_TREE_MAX_WIDTH = 480;
export const FILE_TREE_MAX_CONTAINER_RATIO = 0.55;

const pageView: { choice: number | undefined } = { choice: undefined };

const listeners = new Set<() => void>();

export function clampFileTreeWidth(width: number, containerWidth?: number): number {
  const maxWidth = containerWidth !== undefined && containerWidth > 0
    ? Math.min(
      FILE_TREE_MAX_WIDTH,
      Math.max(FILE_TREE_MIN_WIDTH, Math.floor(containerWidth * FILE_TREE_MAX_CONTAINER_RATIO)),
    )
    : FILE_TREE_MAX_WIDTH;
  if (!Number.isFinite(width)) return FILE_TREE_DEFAULT_WIDTH;
  return Math.min(maxWidth, Math.max(FILE_TREE_MIN_WIDTH, Math.round(width)));
}

function parseFileTreeWidth(raw: string): number | undefined {
  const parsed = Number(raw);
  if (!Number.isFinite(parsed) || parsed <= 0) return undefined;
  return clampFileTreeWidth(parsed);
}

export function readFileTreeWidth(storage: BrowserStorage): number {
  const stored = storage.read(FILE_TREE_WIDTH_KEY);
  switch (stored.state) {
    case "found":
      return parseFileTreeWidth(stored.value) ?? FILE_TREE_DEFAULT_WIDTH;
    case "absent":
      return FILE_TREE_DEFAULT_WIDTH;
    case "unavailable":
      return pageView.choice ?? FILE_TREE_DEFAULT_WIDTH;
  }
}

export function writeFileTreeWidth(storage: BrowserStorage, width: number): void {
  const clamped = clampFileTreeWidth(width);
  pageView.choice = clamped;
  storage.write(FILE_TREE_WIDTH_KEY, String(clamped));
  for (const listener of listeners) listener();
}

export function useFileTreeWidth(): [width: number, setWidth: (width: number) => void] {
  const browser = useBrowser();
  const storage = browser.local;
  const width = useSyncExternalStore(
    (listener) => {
      listeners.add(listener);
      return () => listeners.delete(listener);
    },
    () => readFileTreeWidth(storage),
    () => FILE_TREE_DEFAULT_WIDTH,
  );
  const setWidth = useCallback(
    (next: number) => {
      writeFileTreeWidth(storage, next);
    },
    [storage],
  );
  return [width, setWidth];
}
