"use client";

import { useCallback } from "react";

import { useBreakpoint } from "../layout/breakpoint";
import { useStore } from "../state/store";
import { useUserSettings } from "../state/use-user-settings";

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
  const { settings, setSetting } = useUserSettings({ optimisticKey: INSPECTOR_OPEN_SETTING });
  const mobileOpen = useStore((s) => s.mobileInspectorOpen);
  const setMobileOpen = useStore((s) => s.setMobileInspectorOpen);

  const open = isLarge
    ? settings[INSPECTOR_OPEN_SETTING] === true
    : mobileOpen;

  const setOpen = useCallback((next: boolean) => {
    if (next === open) return;
    if (!next) useStore.getState().setInspectorFocus(null);
    if (isLarge) {
      setSetting(INSPECTOR_OPEN_SETTING, next);
    } else {
      setMobileOpen(next);
    }
  }, [isLarge, open, setSetting, setMobileOpen]);

  const toggle = useCallback(() => setOpen(!open), [open, setOpen]);
  return { open, setOpen, toggle };
}
