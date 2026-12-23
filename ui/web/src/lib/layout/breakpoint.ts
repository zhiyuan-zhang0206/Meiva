"use client";

// R4 layer 4 — the ONE breakpoint source (design v0.6 §5.5).
// Every responsive decision derives from useBreakpoint(); no second mobile
// implementation (invariant 4). Three mechanisms (useMediaQuery + prop
// branches / CSS media queries + dual always-mounted components / in-component
// compact branches) converge to one: breakpoint + conditional render.
//
// Boundaries — 768 (Tailwind md — the narrow/full-width boundary the timeline
// and sidebar already use) / lg (1024 — the desktop split boundary fleet and
// the inspector use).

import { useEffect, useState } from "react";

import { useBrowser } from "@/lib/browser/browser-provider";
import { pinnedShellWidth } from "@/lib/browser/viewport";
import { useMediaQuery } from "./use-media-query";

export const BREAKPOINT_MD_PX = 768;
export const BREAKPOINT_LG_PX = 1024;

export interface Breakpoint {
  /** Viewport below md (768px): full-width timeline/composer, drawer sidebar, full-screen inspector. */
  isNarrow: boolean;
  /** Viewport at or above lg (1024px): side-by-side fleet split, floating inspector overlay. */
  isLarge: boolean;
}

/** SSR-safe single breakpoint source. A hydrating load starts on the
 *  narrow/mobile frame (the server snapshot) and corrects after hydration —
 *  accepted everywhere; a client-side navigation reads the real viewport in
 *  its first render (useMediaQuery's useSyncExternalStore snapshot), so a
 *  route change never paints the wrong frame. */
export function useBreakpoint(): Breakpoint {
  const browser = useBrowser();
  const mediaNarrow = !useMediaQuery(`(min-width: ${BREAKPOINT_MD_PX}px)`);
  const mediaLarge = useMediaQuery(`(min-width: ${BREAKPOINT_LG_PX}px)`);
  const [pinnedWidth, setPinnedWidth] = useState<number | null>(null);
  useEffect(() => {
    const sync = () => {
      setPinnedWidth(pinnedShellWidth(browser.viewport.read()));
    };
    sync();
    const unsubscribe = browser.viewport.subscribe(sync);
    window.addEventListener("resize", sync);
    return () => {
      unsubscribe();
      window.removeEventListener("resize", sync);
    };
  }, [browser]);
  const isNarrow = pinnedWidth !== null ? pinnedWidth < BREAKPOINT_MD_PX : mediaNarrow;
  const isLarge = pinnedWidth !== null ? pinnedWidth >= BREAKPOINT_LG_PX : mediaLarge;
  return { isNarrow, isLarge };
}
