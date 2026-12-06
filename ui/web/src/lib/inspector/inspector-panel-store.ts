"use client";

import { useMutationState } from "@tanstack/react-query";
import { useCallback } from "react";

import { useBreakpoint } from "../layout/breakpoint";
import { useStore } from "../state/store";
import { userSettingWriteKey, useUserSettings } from "../state/use-user-settings";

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
  const { settings, setSetting, isLoading } = useUserSettings({ orderedKey: INSPECTOR_OPEN_SETTING });
  const pendingChoices = useMutationState({
    filters: { mutationKey: userSettingWriteKey(INSPECTOR_OPEN_SETTING), status: "pending" },
    select: ({ state: { variables } }) =>
      typeof variables === "object" && variables !== null && "value" in variables ? variables.value : undefined,
  });
  const mobileOpen = useStore((s) => s.mobileInspectorOpen);
  const setMobileOpen = useStore((s) => s.setMobileInspectorOpen);

  const open = isLarge
    ? (pendingChoices.at(-1) ?? settings[INSPECTOR_OPEN_SETTING]) === true
    : mobileOpen;

  const setOpen = useCallback((next: boolean) => {
    if (next === open && !(isLarge && isLoading)) return;
    if (!next) useStore.getState().setInspectorFocus(null);
    if (isLarge) {
      setSetting(INSPECTOR_OPEN_SETTING, next);
    } else {
      setMobileOpen(next);
    }
  }, [isLarge, isLoading, open, setSetting, setMobileOpen]);

  const toggle = useCallback(() => setOpen(!open), [open, setOpen]);
  return { open, setOpen, toggle };
}
