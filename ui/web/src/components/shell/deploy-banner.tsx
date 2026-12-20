"use client";

import { useSyncExternalStore } from "react";

import { Button } from "@/components/ui/button";
import { cn } from "@/lib/format/utils";
import { FLEX } from "@/lib/layout/layout";
import type { DeployState } from "@/lib/transport/deploy-state";

interface DeployBannerProps {
  state: DeployState;
  reload: () => void;
}

export function DeployBanner({ state, reload }: DeployBannerProps) {
  const { refreshAvailable, draft } = useSyncExternalStore(state.subscribe, state.getSnapshot, state.getSnapshot);
  const blocked = draft === "attachments" || draft === "unsaved";
  if (!refreshAvailable) return null;
  return (
    <div className={cn(
      "shrink-0 items-center justify-between gap-3 border-b border-border bg-muted/40 px-4 py-2 text-sm text-foreground",
      FLEX,
    )}>
      <span role="status">
        A new version is available. Refresh to load it.
        {blocked && (
          <span className="block">{draft === "attachments" ? "Send or remove the unsent attachments before refreshing." : "Could not save your text draft. Copy or send it before refreshing."}</span>
        )}
      </span>
      <Button size="sm" variant="secondary" disabled={blocked} onClick={reload}>
        Refresh
      </Button>
    </div>
  );
}
