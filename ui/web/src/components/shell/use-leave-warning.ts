"use client";

import { useEffect } from "react";

import { hasUnsettledSends, useLocalSends } from "@/lib/state/local-sends";

// meiva:note
// A message not yet taken by the host lives only in this page, so closing or reloading the tab
// would lose it. The browser asks first, only while there is such a message.
// meiva:link ui/web/src/docs/frontend-data-flow/optimistic-send.md
export function useLeaveWarning(): void {
  const unsettled = useLocalSends(hasUnsettledSends);
  useEffect(() => {
    if (!unsettled) return;
    const warn = (event: BeforeUnloadEvent) => { event.preventDefault(); };
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, [unsettled]);
}
