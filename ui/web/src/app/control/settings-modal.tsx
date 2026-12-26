"use client";

import * as DialogPrimitive from "@radix-ui/react-dialog";
import { X } from "lucide-react";
import { useCallback, useEffect } from "react";

import { AppSettingsEntry, type AppBridge, useAppBridge } from "@/components/app/app-settings";
import { cn } from "@/lib/format/utils";
import { FLEX, FLEX_COL, OVERFLOW_HIDDEN } from "@/lib/layout/layout";
import { SETTINGS_TITLE } from "@/lib/shared-copy";
import { useStore } from "@/lib/state/store";

export interface SettingsModalProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  bridge: AppBridge;
}

// meiva:link ui/web/src/docs/frontend-components/control-page-load.md
export function SettingsModal({
  open,
  onOpenChange,
  bridge,
}: SettingsModalProps) {
  return (
    <DialogPrimitive.Root open={open} onOpenChange={onOpenChange}>
      <DialogPrimitive.Portal>
        <DialogPrimitive.Overlay
          data-slot="settings-modal-overlay"
          className="fixed inset-0 z-50 bg-black/50 backdrop-blur-[1px] data-[state=open]:animate-in data-[state=closed]:animate-out data-[state=closed]:fade-out-0 data-[state=open]:fade-in-0"
        />
        <DialogPrimitive.Content
          data-slot="settings-modal-content"
          data-testid="settings-modal"
          className={cn(
            "fixed inset-0 z-50 h-[var(--visual-viewport-height,100dvh)] w-[var(--visual-viewport-width,100vw)] bg-background text-foreground outline-none pt-[env(safe-area-inset-top)] pb-[env(safe-area-inset-bottom)]",
            "md:inset-auto md:top-1/2 md:left-1/2 md:h-auto md:w-[min(92vw,440px)] md:-translate-x-1/2 md:-translate-y-1/2 md:rounded-xl md:border md:border-border md:pt-0 md:pb-0 md:shadow-2xl",
            "duration-150 data-[state=open]:animate-in data-[state=closed]:animate-out data-[state=closed]:fade-out-0 data-[state=open]:fade-in-0 md:data-[state=closed]:zoom-out-95 md:data-[state=open]:zoom-in-95",
            FLEX,
            FLEX_COL,
            OVERFLOW_HIDDEN,
          )}
        >
          <header className={cn("shrink-0 items-center justify-between border-b border-border px-5 py-3", FLEX)}>
            <DialogPrimitive.Title className="text-sm font-semibold">
              {SETTINGS_TITLE}
            </DialogPrimitive.Title>
            <DialogPrimitive.Description className="sr-only">
              Manage app settings.
            </DialogPrimitive.Description>
            <DialogPrimitive.Close
              aria-label="Close"
              className="rounded-md p-1.5 -mr-1.5 text-muted-foreground transition-colors hover:bg-muted hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            >
              <X className="size-4" aria-hidden />
            </DialogPrimitive.Close>
          </header>
          <div className="px-5 py-5 space-y-4">
            <div className="border-b border-border pb-2">
              <h2 className="text-base font-semibold text-foreground">{"App"}</h2>
              <p className="mt-0.5 text-xs text-muted-foreground">
                {"Open the desktop app settings page."}
              </p>
            </div>
            <AppSettingsEntry bridge={bridge} />
          </div>
        </DialogPrimitive.Content>
      </DialogPrimitive.Portal>
    </DialogPrimitive.Root>
  );
}

// meiva:link ui/web/src/docs/frontend-components/control-page-load.md
export function SettingsModalHost() {
  const appBridge = useAppBridge();
  const open = useStore((s) => s.settingsModalOpen);
  const closeSettingsModal = useStore((s) => s.closeSettingsModal);
  const toggleSettingsModal = useStore((s) => s.toggleSettingsModal);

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
        toggleSettingsModal();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [appBridge, toggleSettingsModal]);

  const handleOpenChange = useCallback(
    (nextOpen: boolean) => {
      if (!nextOpen) closeSettingsModal();
    },
    [closeSettingsModal],
  );

  if (!appBridge) return null;

  return (
    <SettingsModal
      open={open}
      onOpenChange={handleOpenChange}
      bridge={appBridge}
    />
  );
}
