"use client";

import { useEffect, useSyncExternalStore } from "react";

import { useAuth } from "@/lib/auth/auth-context";
import type { NotificationSnapshotWire } from "@/lib/contracts/types";
import type { LiveChatClient } from "@/lib/transport/host/live";
import { startNotificationBridge } from "./notification-bridge";

export interface AppUpdatePrompt {
  readonly status: "available" | "installing" | "download-fallback";
  readonly versionName: string;
  readonly versionCode: number;
  readonly text: string;
  readonly actionLabel: string;
  readonly downloadPage: string | null;
  readonly install: () => void;
  readonly dismiss: () => void;
}

export interface HostShellPayload {
  readonly version?: string;
  readonly platform?: string;
  readonly attachTitlebar?: (header: HTMLElement) => () => void;
  readonly entryUrl?: string | null;
  readonly invoke?: (command: string, args?: unknown) => Promise<unknown>;
  readonly update?: AppUpdatePrompt | null;
}

export interface AppBridge {
  readonly openSettings: (unavailableHosts?: readonly string[]) => Promise<unknown>;
  readonly update: AppUpdatePrompt | null;
}

let lastInvoke: ((command: string, args?: unknown) => Promise<unknown>) | null = null;
let lastUpdate: AppUpdatePrompt | null = null;
let lastBridge: AppBridge | null = null;

export function readAppBridge(): AppBridge | null {
  if (typeof window === "undefined") return null;
  const host = window.__MEIVA_APP__;
  if (!host || typeof host.invoke !== "function") {
    lastInvoke = null;
    lastUpdate = null;
    lastBridge = null;
    return null;
  }
  const invoke = host.invoke;
  const update = host.update ?? null;
  if (invoke !== lastInvoke || update !== lastUpdate || lastBridge === null) {
    lastInvoke = invoke;
    lastUpdate = update;
    lastBridge = {
      openSettings: (unavailableHosts) => invoke("app_open_settings", { unavailableHosts }),
      update,
    };
  }
  return lastBridge;
}

function subscribeAppBridge(onStoreChange: () => void): () => void {
  if (typeof window === "undefined") return () => undefined;
  window.addEventListener("meiva-app-config", onStoreChange);
  window.addEventListener("meiva-app-update", onStoreChange);
  return () => {
    window.removeEventListener("meiva-app-config", onStoreChange);
    window.removeEventListener("meiva-app-update", onStoreChange);
  };
}

function serverSnapshot(): AppBridge | null {
  return null;
}

export function useAppBridge(): AppBridge | null {
  return useSyncExternalStore(subscribeAppBridge, readAppBridge, serverSnapshot);
}

export function attachNativeTitlebar(header: HTMLElement | null): (() => void) | undefined {
  if (header) return window.__MEIVA_APP__?.attachTitlebar?.(header);
  return undefined;
}

function readNotificationInvoke() {
  const host = window.__MEIVA_APP__;
  return host?.platform === "android" || host?.platform === "macos" ? host.invoke ?? null : null;
}

export function NativeNotifications({ readSnapshot, followList }: {
  readonly readSnapshot: (signal: AbortSignal) => Promise<NotificationSnapshotWire>;
  readonly followList: LiveChatClient["followList"];
}) {
  const { status } = useAuth();
  const invoke = useSyncExternalStore(subscribeAppBridge, readNotificationInvoke, () => null);
  useEffect(() => {
    if (status === "authenticated" && invoke !== null) {
      return startNotificationBridge(invoke, readSnapshot, () => ({
        visible: document.visibilityState === "visible",
        focused: document.hasFocus(),
        search: window.location.search,
      }), (message, error) => console.error(message, error), (changed) => {
        // Notifications arrive while the App is in the background, so this holds the stream then.
        const held = followList({ changed: (kind) => { if (kind === "notifications") changed(); } });
        held.update({ open: true });
        return () => held.close();
      });
    }
  }, [status, invoke, readSnapshot, followList]);
  return null;
}
