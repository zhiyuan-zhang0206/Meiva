"use client";

import { useCallback, useEffect } from "react";

import { AppNotice } from "@/components/ui/app-notice";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/format/utils";
import { FLEX } from "@/lib/layout/layout";
import { useStore } from "@/lib/state/store";
import { useLiveChatView } from "@/lib/transport/transport-context";

import {
  type AppBridge,
  type AppUpdatePrompt,
  readAppBridge,
  useAppBridge,
} from "./bridge";

export { type AppBridge, type AppUpdatePrompt, readAppBridge, useAppBridge };

export const OPEN_APP_SETTINGS_FAILED = "The app did not open its settings page.";

export function useOpenAppSettings() {
  const appBridge = useAppBridge();
  const unavailableHosts = useLiveChatView()?.unavailableHosts;
  const setMobileSidebarOpen = useStore((s) => s.setMobileSidebarOpen);
  const showToast = useStore((s) => s.showToast);
  const openSettings = useCallback(() => {
    if (!appBridge) return;
    setMobileSidebarOpen(false);
    void appBridge.openSettings(unavailableHosts).catch(() => showToast(OPEN_APP_SETTINGS_FAILED));
  }, [appBridge, setMobileSidebarOpen, showToast, unavailableHosts]);
  return appBridge ? openSettings : null;
}

export function AppSettingsShortcut() {
  const openSettings = useOpenAppSettings();
  useEffect(() => {
    if (!openSettings) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (
        !event.defaultPrevented &&
        (event.metaKey || event.ctrlKey) &&
        !event.altKey &&
        !event.shiftKey &&
        event.key === ","
      ) {
        event.preventDefault();
        openSettings();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [openSettings]);

  return null;
}

export function AppUpdateBanner() {
  const bridge = useAppBridge();
  const update = bridge?.update;
  if (!update) return null;
  return (
    <AppNotice role="region" aria-label="App update" data-meiva-app="update-banner">
      <span>{update.text}</span>
      <div className={cn("shrink-0 items-center gap-2", FLEX)}>
        <Button
          size="sm"
          disabled={update.status === "installing"}
          onClick={() => update.install()}
        >
          {update.actionLabel}
        </Button>
        <Button size="sm" variant="ghost" onClick={() => update.dismiss()}>
          Later
        </Button>
      </div>
    </AppNotice>
  );
}
