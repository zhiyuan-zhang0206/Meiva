"use client";

import { useMutationState, useQueryClient } from "@tanstack/react-query";
import { useCallback } from "react";

import { useBreakpoint } from "../layout/breakpoint";
import { useStore } from "../state/store";
import { SETTINGS_QUERY_KEY, userSettingWriteKey, useUserSettings } from "../state/use-user-settings";

const INSPECTOR_OPEN_SETTING = "display.inspector_open";

export interface InspectorWindowState {
  inspectorHours: number | null;
  setInspectorHours: (hours: number | null) => void;
}

export function useInspectorHours(): InspectorWindowState {
  const inspectorHours = useStore((s) => s.inspectorHours);
  const setInspectorHours = useStore((s) => s.setInspectorHours);
  return { inspectorHours, setInspectorHours };
}

export function useInspectorOpen(): { open: boolean; setOpen: (open: boolean) => void; toggle: () => void } {
  const { isLarge } = useBreakpoint();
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

  const open = isLarge
    ? (pendingChoice ?? settings[INSPECTOR_OPEN_SETTING]) === true
    : mobileOpen;

  const setOpen = useCallback((next: boolean) => {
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
  }, [isLarge, pendingChoice, queryClient, setSetting, setMobileOpen]);

  const toggle = useCallback(() => setOpen(!open), [open, setOpen]);
  return { open, setOpen, toggle };
}
