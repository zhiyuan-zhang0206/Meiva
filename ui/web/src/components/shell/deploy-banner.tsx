"use client";

import { useEffect, useSyncExternalStore } from "react";

import { Button } from "@/components/ui/button";
import { useBrowser } from "@/lib/browser/browser-provider";
import { cn } from "@/lib/format/utils";
import { FLEX } from "@/lib/layout/layout";
import { hasUnsettledSends, useLocalSends } from "@/lib/state/local-sends";
import { hasStagedUploads, useStagedUploads } from "@/lib/state/staged-uploads";
import { deployReloadKey, type DeployState } from "@/lib/transport/deploy-state";

interface DeployBannerProps {
  state: DeployState;
  reload: () => void;
}

const NON_TEXT_INPUT_TYPES = new Set([
  "button",
  "checkbox",
  "color",
  "file",
  "hidden",
  "image",
  "radio",
  "range",
  "reset",
  "submit",
]);

function isEditableElement(element: Element | null): boolean {
  if (element === null) return false;
  if (element.tagName === "TEXTAREA") return true;
  if (element.tagName === "INPUT") {
    const type = (element.getAttribute("type") ?? "text").toLowerCase();
    return !NON_TEXT_INPUT_TYPES.has(type);
  }
  if (element instanceof HTMLElement && element.isContentEditable) return true;
  const editableAncestor = element.closest("[contenteditable]");
  if (editableAncestor === null) return false;
  return editableAncestor.getAttribute("contenteditable")?.toLowerCase() !== "false";
}

export function DeployBanner({ state, reload }: DeployBannerProps) {
  const { session } = useBrowser();
  const snapshot = useSyncExternalStore(state.subscribe, state.getSnapshot, state.getSnapshot);
  const { refreshAvailable, draft } = snapshot;
  const staged = useStagedUploads(hasStagedUploads);
  const sending = useLocalSends(hasUnsettledSends);
  const blocked = staged || sending || draft === "unsaved";
  const reloadKey = refreshAvailable ? deployReloadKey(snapshot) : null;

  useEffect(() => {
    if (reloadKey === null || blocked) return;

    let composing = false;
    let pendingTimer: ReturnType<typeof setTimeout> | null = null;
    let attempted = false;

    const cancelPending = () => {
      if (pendingTimer !== null) {
        clearTimeout(pendingTimer);
        pendingTimer = null;
      }
    };

    const tryAutoReload = (): boolean => {
      if (attempted) return true;
      const current = state.getSnapshot();
      if (!current.refreshAvailable || current.draft === "unsaved" ||
          hasStagedUploads(useStagedUploads.getState()) || hasUnsettledSends(useLocalSends.getState())) {
        return false;
      }
      if (composing || isEditableElement(document.activeElement)) return false;
      const key = deployReloadKey(current);
      // Fail closed when session storage cannot persist the per-release guard.
      if (session.read(key).state !== "absent" || session.write(key, "1") !== "stored") {
        attempted = true;
        return true;
      }
      attempted = true;
      reload();
      return true;
    };

    if (tryAutoReload()) return;

    const scheduleCheck = () => {
      cancelPending();
      pendingTimer = setTimeout(() => {
        pendingTimer = null;
        tryAutoReload();
      }, 0);
    };

    const onFocusIn = (event: FocusEvent) => {
      if (isEditableElement(event.target instanceof Element ? event.target : null)) {
        cancelPending();
      }
    };
    const onFocusOut = (event: FocusEvent) => {
      if (isEditableElement(event.relatedTarget instanceof Element ? event.relatedTarget : null)) {
        cancelPending();
        return;
      }
      scheduleCheck();
    };
    const onCompositionStart = () => {
      composing = true;
      cancelPending();
    };
    const onCompositionEnd = () => {
      composing = false;
      scheduleCheck();
    };

    document.addEventListener("focusin", onFocusIn, true);
    document.addEventListener("focusout", onFocusOut, true);
    document.addEventListener("compositionstart", onCompositionStart, true);
    document.addEventListener("compositionend", onCompositionEnd, true);
    return () => {
      cancelPending();
      document.removeEventListener("focusin", onFocusIn, true);
      document.removeEventListener("focusout", onFocusOut, true);
      document.removeEventListener("compositionstart", onCompositionStart, true);
      document.removeEventListener("compositionend", onCompositionEnd, true);
    };
  }, [blocked, reload, reloadKey, session, state]);

  if (!refreshAvailable) return null;
  return (
    <div className={cn(
      "shrink-0 items-center justify-between gap-3 border-b border-border bg-muted/40 px-4 py-2 text-sm text-foreground",
      FLEX,
    )}>
      <span role="status">
        A new version is available. Refresh to load it.
        {blocked && (
          <span className="block">{staged ? "Send or remove the unsent attachments before refreshing." : sending ? "A message is still being sent." : "Could not save your text draft. Copy or send it before refreshing."}</span>
        )}
      </span>
      <Button size="sm" variant="secondary" disabled={blocked} onClick={reload}>
        Refresh
      </Button>
    </div>
  );
}
