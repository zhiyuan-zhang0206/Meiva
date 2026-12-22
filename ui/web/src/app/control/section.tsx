"use client";

// meiva:note
// One section of the Settings modal: a stable `id`, an always-rendered heading
// (so the section stays Ctrl-F reachable), the body, and a visibility provider
// that pauses only the section's polling once it scrolls out of view.
//
// The heading paints with the route; the body claims a slice of the shared mount
// queue, which releases one waiting subtree per idle callback - mounting nine
// bodies in the same transition is what held the URL back, and mounting them all
// in one idle callback kept the main thread busy afterwards. Queries still start
// on the body's mount, long before a reader can scroll to it, so the page still
// lands populated.
// meiva:link ui/web/src/docs/frontend-components/control-page-load.md

import { type ReactNode } from "react";

import { useDeferredMount } from "@/lib/layout/use-client-ready";

import { SectionVisibilityProvider, useInView } from "./visibility";

export function ControlSection({
  id,
  label,
  description,
  children,
}: {
  id: string;
  label: string;
  description?: ReactNode;
  children: ReactNode;
}) {
  const [ref, inView] = useInView();
  const mounted = useDeferredMount();
  return (
    <section id={id} ref={ref}>
      <header className="mb-3 border-b border-border pb-1">
        <h2 className="text-lg font-semibold text-foreground">{label}</h2>
        {description ? (
          <p className="mt-0.5 text-xs text-muted-foreground">{description}</p>
        ) : null}
      </header>
      {mounted ? (
        <SectionVisibilityProvider visible={inView}>{children}</SectionVisibilityProvider>
      ) : null}
    </section>
  );
}
