"use client";

// meiva:note
// ToastHost — the ONE renderer for the store's toast slot, mounted at the
// app root (Providers) so an error toast from ANY route (/control, /fleet,
// /insights, …) is actually visible. Stacking context z-[100] ensures open
// Radix Dialog / Popover overlays (z-50 portals at end of document.body) never
// cover or dim error toasts.
// role="alert" makes the toast reach a screen reader immediately (errors
// visible to every perception channel — R4 invariant 3).

import { InlineError } from "@/components/ui/inline-error";
import { cn } from "@/lib/format/utils";
import { FLEX } from "@/lib/layout/layout";
import { useStore } from "@/lib/state/store";

export function ToastHost() {
  const toast = useStore((s) => s.toast);
  const action = useStore((s) => s.toastAction);
  if (!toast) return null;
  return (
    <div className="fixed right-4 bottom-24 z-[100] max-w-[min(28rem,calc(var(--visual-viewport-width,100vw)-2rem))]">
      {action ? (
        <div className={cn(FLEX, "items-center gap-3 rounded-md border border-border bg-popover px-3 py-2 text-sm text-popover-foreground shadow-lg")}>
          <span role="status">{toast}</span>
          <button type="button" className="rounded px-1 font-medium underline focus-visible:outline-ring" onClick={() => {
            useStore.setState({ toast: null, toastAction: undefined });
            action.run();
          }}>
            {action.label}
          </button>
        </div>
      ) : <InlineError surface="floating" role="alert">
        {toast}
      </InlineError>}
    </div>
  );
}
