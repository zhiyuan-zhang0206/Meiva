"use client";

// Warms the syntax-highlighter chunk (prism-react-renderer, lazy-loaded by
// python-code.tsx) once the page has painted and gone idle, so that by the
// time a user actually expands a code block the module is already resolved
// and highlighting is synchronous — instead of shipping the ~85KB library in
// the route's initial bundle (ui/web/scripts/check-first-load-js.mjs budget;
// see python-code.tsx for the lazy-load + intent-prefetch contract).
//
// Mount once per page that can show code blocks (home timeline,
// Settings > Schedules' script viewer) — not in the root layout, since not
// every route needs it.
//
// requestIdleCallback runs after paint and pending input have been
// serviced, with a timeout so a busy tab (idle callback starved by other
// work) still warms the chunk eventually. Safari has no
// requestIdleCallback at all, hence the setTimeout fallback.
import { useEffect } from "react";

import { usePythonCodeHighlighter } from "@/components/content/python-code";
import { useBrowser } from "@/lib/browser/browser-provider";

const IDLE_TIMEOUT_MS = 4000;
const FALLBACK_DELAY_MS = 2000;

export function CodeHighlighterPreloader() {
  const highlighter = usePythonCodeHighlighter();
  const browser = useBrowser();
  // meiva:note
  // The idle slice comes from the browser port: the page's own requestIdleCallback with the
  // deadline above, and the page's timer on a browser that has none.
  useEffect(
    () =>
      browser.idle.schedule(() => void highlighter.preload(), {
        deadlineMs: IDLE_TIMEOUT_MS,
        fallbackDelayMs: FALLBACK_DELAY_MS,
      }),
    [browser, highlighter],
  );

  return null;
}
