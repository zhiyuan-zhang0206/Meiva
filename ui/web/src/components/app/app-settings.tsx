"use client";

import { useEffect } from "react";

import { AppNotice } from "@/components/ui/app-notice";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/format/utils";
import { FLEX } from "@/lib/layout/layout";
import { useStore } from "@/lib/state/store";

import {
  type AppBridge,
  type AppUpdatePrompt,
  readAppBridge,
  useAppBridge,
} from "./bridge";

export { type AppBridge, type AppUpdatePrompt, readAppBridge, useAppBridge };

export const OPEN_APP_SETTINGS_FAILED = "The app did not open its settings page.";

export function openNativeAppSettings(
  bridge: AppBridge,
  onFailure: (message: string) => void,
): void {
  void bridge.openSettings().catch(() => onFailure(OPEN_APP_SETTINGS_FAILED));
}

export function AppSettingsShortcut() {
  const appBridge = useAppBridge();
  const setMobileSidebarOpen = useStore((s) => s.setMobileSidebarOpen);
  const showToast = useStore((s) => s.showToast);

  useEffect(() => {
    if (!appBridge) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (
        !event.defaultPrevented &&
        (event.metaKey || event.ctrlKey) &&
        !event.altKey &&
        !event.shiftKey &&
        event.key === ","
      ) {
        event.preventDefault();
        setMobileSidebarOpen(false);
        openNativeAppSettings(appBridge, showToast);
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [appBridge, setMobileSidebarOpen, showToast]);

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
