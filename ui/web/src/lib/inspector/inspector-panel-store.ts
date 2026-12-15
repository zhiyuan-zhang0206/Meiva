"use client";

import { useMutationState, useQueryClient } from "@tanstack/react-query";
import { useCallback, useSyncExternalStore } from "react";

import type { BrowserStorage } from "../browser/browser";
import { useBrowser } from "../browser/browser-provider";
import { useBreakpoint } from "../layout/breakpoint";
import { useStore } from "../state/store";
import { SETTINGS_QUERY_KEY, userSettingWriteKey, useUserSettings } from "../state/use-user-settings";

import { useFrozenChat } from "../transport/transport-context";

const INSPECTOR_OPEN_SETTING = "display.inspector_open";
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
  const { isLarge } = useBreakpoint();
  const frozenChat = useFrozenChat();
  const storage = useBrowser().session;
  const activeId = useStore((s) => typeof s.activeId === "number" ? s.activeId : null);
  const frozenOpen = useSyncExternalStore(
    subscribeFrozenInspector,
    () => frozenChat && readFrozenInspectorOpen(storage, activeId),
    closedInspectorSnapshot,
  );
  const queryClient = useQueryClient();
  const { settings, setSetting } = useUserSettings({ orderedKey: INSPECTOR_OPEN_SETTING });
  const pendingChoices = useMutationState({
    filters: { mutationKey: userSettingWriteKey(INSPECTOR_OPEN_SETTING), status: "pending" },
    select: ({ state: { variables } }) =>
      typeof variables === "object" && variables !== null && "value" in variables ? variables.value : undefined,
  });
  const mobileOpen = useStore((s) => s.mobileInspectorOpen);
  const setMobileOpen = useStore((s) => s.setMobileInspectorOpen);
  const pendingChoice = pendingChoices.at(-1);

  const open = frozenChat ? frozenOpen : isLarge
    ? (pendingChoice ?? settings[INSPECTOR_OPEN_SETTING]) === true
    : mobileOpen;

  const setOpen = useCallback((next: boolean, agentId?: number) => {
    if (frozenChat) {
      const store = useStore.getState();
      const selected = agentId ?? (typeof store.activeId === "number" ? store.activeId : null);
      if (!next && store.inspectorFocus?.agentId === selected) store.setInspectorFocus(null);
      if (selected !== null && next !== readFrozenInspectorOpen(storage, selected)) {
        writeFrozenInspectorOpen(storage, selected, next);
      }
      return;
    }
    const currentSettings = queryClient.getQueryData<Record<string, unknown>>(SETTINGS_QUERY_KEY);
    const current = isLarge
      ? (pendingChoice ?? currentSettings?.[INSPECTOR_OPEN_SETTING]) === true
      : useStore.getState().mobileInspectorOpen;
    if (next === current && !(isLarge && queryClient.isFetching({ queryKey: SETTINGS_QUERY_KEY }))) return;
    if (!next) useStore.getState().setInspectorFocus(null);
    if (isLarge) {
      setSetting(INSPECTOR_OPEN_SETTING, next);
    } else {
      setMobileOpen(next);
    }
  }, [frozenChat, storage, isLarge, pendingChoice, queryClient, setSetting, setMobileOpen]);

  const toggle = useCallback(() => setOpen(!open), [open, setOpen]);
  return { open, setOpen, toggle };
}
