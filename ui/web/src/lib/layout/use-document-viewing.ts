"use client";

// Whether the page is being watched: visible and focused. This is the one rule that gates
// automatic read-state advances (advance_chat_seen / clear_chat_unread); the notification bridge
// applies the same predicate, parity-checked against the shared notification fixture.

import { useEffect, useState, useSyncExternalStore } from "react";

export interface DocumentViewingSource {
  visibilityState(): string;
  hasFocus(): boolean;
  subscribe(onChange: () => void): () => void;
}

export function systemDocumentViewing(): DocumentViewingSource {
  return {
    visibilityState: () => (typeof document === "undefined" ? "hidden" : document.visibilityState),
    hasFocus: () =>
      typeof document !== "undefined" &&
      typeof document.hasFocus === "function" &&
      document.hasFocus(),
    subscribe(onChange) {
      document.addEventListener("visibilitychange", onChange);
      window.addEventListener("focus", onChange);
      window.addEventListener("blur", onChange);
      return () => {
        document.removeEventListener("visibilitychange", onChange);
        window.removeEventListener("focus", onChange);
        window.removeEventListener("blur", onChange);
      };
    },
  };
}

export function isViewingDocument(source: DocumentViewingSource): boolean {
  return source.visibilityState() === "visible" && source.hasFocus();
}

export function useDocumentViewing(source?: DocumentViewingSource): boolean {
  const [resolved] = useState(() => source ?? systemDocumentViewing());
  const [isViewing, setIsViewing] = useState(() => isViewingDocument(resolved));
  useEffect(() => {
    const sync = () => setIsViewing(isViewingDocument(resolved));
    const stop = resolved.subscribe(sync);
    sync();
    return stop;
  }, [resolved]);
  return isViewing;
}

function subscribeVisibility(onChange: () => void): () => void {
  document.addEventListener("visibilitychange", onChange);
  return () => document.removeEventListener("visibilitychange", onChange);
}

// Whether the page can be seen at all, focused or not: false in a background tab.
export function useDocumentVisible(): boolean {
  return useSyncExternalStore(
    subscribeVisibility,
    () => document.visibilityState === "visible",
    () => false,
  );
}
