"use client";

import { useCallback, useSyncExternalStore } from "react";

import type { BrowserStorage } from "../browser/browser";
import { useBrowser } from "../browser/browser-provider";
import { useStore } from "../state/store";

const frozenInspectorChoices = new WeakMap<BrowserStorage, Map<number, boolean>>();
const frozenInspectorListeners = new Set<() => void>();

const frozenInspectorKey = (agentId: number) => `meiva.frozen-chat.inspector:${agentId}`;

function readFrozenInspectorOpen(storage: BrowserStorage, agentId: number | null): boolean {
  if (agentId === null) return false;
  const local = frozenInspectorChoices.get(storage)?.get(agentId);
  if (local !== undefined) return local;
  const saved = storage.read(frozenInspectorKey(agentId));
  return saved.state === "found" && saved.value === "1";
}

function writeFrozenInspectorOpen(storage: BrowserStorage, agentId: number, open: boolean) {
  const key = frozenInspectorKey(agentId);
  const outcome = open ? storage.write(key, "1") : storage.remove(key);
  const choices = frozenInspectorChoices.get(storage) ?? new Map<number, boolean>();
  if (outcome === "unavailable") {
    choices.set(agentId, open);
    frozenInspectorChoices.set(storage, choices);
  } else {
    choices.delete(agentId);
  }
  for (const notify of frozenInspectorListeners) notify();
}

function subscribeFrozenInspector(listener: () => void) {
  frozenInspectorListeners.add(listener);
  return () => { frozenInspectorListeners.delete(listener); };
}

function closedInspectorSnapshot() {
  return false;
}

export interface InspectorWindowState {
  inspectorHours: number | null;
  setInspectorHours: (hours: number | null) => void;
}

export function useInspectorHours(): InspectorWindowState {
  const inspectorHours = useStore((s) => s.inspectorHours);
  const setInspectorHours = useStore((s) => s.setInspectorHours);
  return { inspectorHours, setInspectorHours };
}

export function useInspectorOpen(): { open: boolean; setOpen: (open: boolean, agentId?: number) => void; toggle: () => void } {
  const storage = useBrowser().session;
  const activeId = useStore((s) => typeof s.activeId === "number" ? s.activeId : null);
  const open = useSyncExternalStore(
    subscribeFrozenInspector,
    () => readFrozenInspectorOpen(storage, activeId),
    closedInspectorSnapshot,
  );

  const setOpen = useCallback((next: boolean, agentId?: number) => {
    const store = useStore.getState();
    const selected = agentId ?? (typeof store.activeId === "number" ? store.activeId : null);
    if (!next && store.inspectorFocus?.agentId === selected) store.setInspectorFocus(null);
    if (selected !== null && next !== readFrozenInspectorOpen(storage, selected)) {
      writeFrozenInspectorOpen(storage, selected, next);
    }
  }, [storage]);

  const toggle = useCallback(() => setOpen(!open), [open, setOpen]);
  return { open, setOpen, toggle };
}
