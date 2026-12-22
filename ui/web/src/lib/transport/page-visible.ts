import { useSyncExternalStore } from "react";

import type { PageHandle } from "./transport";

// Whether the page can be seen at all, focused or not: false in a background tab.
export function usePageVisible(page: PageHandle): boolean {
  return useSyncExternalStore(
    (onChange) => {
      page.addEventListener("visibilitychange", onChange);
      return () => page.removeEventListener("visibilitychange", onChange);
    },
    () => page.visibilityState === "visible",
    () => false,
  );
}
