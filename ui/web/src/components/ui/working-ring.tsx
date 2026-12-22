"use client";

import { useLayoutEffect, useRef } from "react";

import { cn } from "@/lib/format/utils";

// meiva:note
// The one "agent is working" indicator: a faint track with a fading light that circles it once
// every 2.7s (`.working-ring` in globals.css). Sidebar rows, the timeline's Working header, the
// steps card and the inspector's running rows all draw it, so a working state reads the same
// everywhere. Each ring pins its CSS animation to the document timeline origin (startTime = 0),
// so every ring on the page turns in phase, including one mounted mid-cycle or handed off
// between components. A reader who asked for reduced motion gets the ring breathing instead.
// `still` draws the same ring without motion, for a step that is current while nothing runs.
// Data loading keeps its own faster `Spinner`; this ring means work in progress, not a fetch.
// meiva:link ui/web/src/docs/frontend-components/timeline-view/loading-ring.md
export function WorkingRing({ className, still = false }: { className?: string; still?: boolean }) {
  const ref = useRef<HTMLSpanElement>(null);
  useLayoutEffect(() => {
    const el = ref.current;
    if (!el || typeof el.getAnimations !== "function") return;
    for (const animation of el.getAnimations()) {
      animation.startTime = 0;
    }
  }, [still]);
  return (
    <span
      ref={ref}
      aria-hidden
      data-testid="working-ring"
      data-still={still ? "true" : undefined}
      className={cn("working-ring inline-block size-3.5 shrink-0 rounded-full", className)}
    />
  );
}
